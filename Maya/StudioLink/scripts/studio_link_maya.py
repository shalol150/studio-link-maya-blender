"""Studio Link | Maya 2024 sender. Drag into Maya or run show() in a Python tab."""
import ctypes, re, subprocess, traceback
import maya.cmds as mc
import maya.OpenMaya as old
import maya.api.OpenMaya as om
import mmap,struct,os,time,json,uuid
from pathlib import Path

# Two independent local channels (production and integration testing).
CHANNEL = 'Local\\StudioLink_v12' + ('_test' if os.environ.get('STUDIOLINK_TEST_CHANNEL')=='1' else '')
PAGE=2097152
# Sequence counters guard against partially written frames. Blender never blocks Maya.
def send_block(buf, start, size, payload, seq):
    if len(payload)>size-16:raise RuntimeError('Link payload too large')
    struct.pack_into('<Q',buf,start,seq*2+1)
    buf[start+16:start+16+len(payload)]=payload
    struct.pack_into('<Q',buf,start+8,len(payload))
    struct.pack_into('<Q',buf,start,seq*2)

def read_block(buf,start,size,prior=None):
    stamp,n=struct.unpack_from('<QQ',buf,start)
    if not stamp or stamp%2 or stamp==prior or n>size-16:return None
    data=buf[start+16:start+16+n]
    if struct.unpack_from('<Q',buf,start)[0]!=stamp:return None
    return stamp,data

def encode(data):return json.dumps(data,ensure_ascii=False,allow_nan=False,separators=(',',':')).encode('utf8')


class Sampler:
    def __init__(self,path,count,faces):
        self.path=path
        sel=old.MSelectionList();sel.add(path)
        self.dag=old.MDagPath();sel.getDagPath(0,self.dag)
        self.count,self.faces=count,faces
        self.allocate()

    def allocate(self):
        count=self.count
        self.points=old.MFloatPointArray()
        self.util=old.MScriptUtil()
        self.util.createFromList([0.]*(count*4),count*4)
        self.ptr=self.util.asFloat4Ptr()

    def normals(self,fn,space=old.MSpace.kWorld):
        # getNormals returns indexed world-space shading normals, including
        # locked face-corner normals deformed by skinning. Storage belongs to us.
        if not hasattr(self,'normal_array'):
            self.normal_array=old.MFloatVectorArray()
            self.normal_util=old.MScriptUtil()
            self.normal_util.createFromList([0.]*(self.normal_count*3),self.normal_count*3)
            self.normal_ptr=self.normal_util.asFloat3Ptr()
        fn.getNormals(self.normal_array,space)
        if self.normal_array.length()!=self.normal_count:
            raise RuntimeError('Normal layout changed. Resync objects and UVs.')
        self.normal_array.get(self.normal_ptr)
        return ctypes.string_at(int(self.normal_ptr),12*self.normal_count)

    def vertices(self):
        if not self.dag.isValid():raise RuntimeError('Mesh removed. Restart link.')
        fn=old.MFnMesh(self.dag)
        fn.getPoints(self.points,old.MSpace.kWorld)
        if self.points.length()!=self.count or fn.numPolygons()!=self.faces:
            raise RuntimeError('Topology changed. Restart link.')
        self.points.get(self.ptr)
        return ctypes.string_at(int(self.ptr),16*self.count)

    def positions(self):
        return self.vertices(),self.normals(old.MFnMesh(self.dag))


class SurfaceSampler(Sampler):
    """Evaluate a NURBS shape as mesh data without creating any scene nodes."""
    def __init__(self,path):
        self.path=path
        sel=old.MSelectionList();sel.add(path)
        self.dag=old.MDagPath();sel.getDagPath(0,self.dag)
        self.mirrored=self.dag.inclusiveMatrix().det4x4()<0
        self.params=p=old.MTesselationParams()
        p.setFormatType(p.kGeneralFormat)
        p.setOutputType(p.kQuads)
        # Equal parameter steps per span avoid camera- or size-dependent detail.
        p.setUIsoparmType(p.kSpanEquiSpaced);p.setVIsoparmType(p.kSpanEquiSpaced)
        p.setUNumber(3);p.setVNumber(3)
        src=old.MFnNurbsSurface(self.dag)
        if src.numSpansInU()*src.numSpansInV()>100000:
            raise ValueError('NURBS surface too dense for live preview: '+path)
        shaders=old.MObjectArray();patches=old.MIntArray()
        src.getConnectedShaders(self.dag.instanceNumber(),shaders,patches)
        mats=[old.MFnDependencyNode(shaders[i]).name() for i in range(shaders.length())]
        if len(mats)>1:
            raise ValueError('Use one material per NURBS surface: '+path)
        owner,fn=self.evaluate()
        self.count=fn.numVertices();self.faces=fn.numPolygons();self.normal_count=fn.numNormals()
        if not self.count or not self.faces or not self.normal_count:
            raise ValueError('Empty NURBS tessellation: '+path)
        self.allocate()
        self.counts=old.MIntArray();self.indices=old.MIntArray()
        self.nc=old.MIntArray();self.nids=old.MIntArray()
        self.max_corners=fn.numFaceVertices()
        self.scratch=old.MScriptUtil()
        self.scratch.createFromList([0]*(fn.numFaceVertices()+1),fn.numFaceVertices()+1)
        self.iptr=self.scratch.asIntPtr()
        self.layout=self.read_layout(fn)
        counts=list(self.counts)
        ids=list(self.indices);normal_ids=list(self.nids)
        uv=[]
        if fn.numUVs():
            u=old.MFloatArray();v=old.MFloatArray();fn.getUVs(u,v)
            sizes=old.MIntArray();indices=old.MIntArray()
            fn.getAssignedUVs(sizes,indices)
            if indices.length()==len(ids):
                uv=[(u[i],v[i]) for i in indices]
        # Reflections change the winding of transformed surface data. Keep
        # positions, normal indices and UV corners in the same face order.
        if self.mirrored:
            offset=0
            for size in counts:
                end=offset+size
                for items in (ids,normal_ids,uv):
                    if items:items[offset:end]=items[offset:end][::-1]
                offset=end
        self.description=dict(name=path.split('|')[-2].split(':')[-1],source=path,n=self.count,
            counts=counts,faces=ids,uv=[x for pair in uv for x in pair],mats=mats,sharp=[],
            slots=[0]*self.faces if mats else [],normalCount=self.normal_count,normalIds=normal_ids)

    def evaluate(self):
        if not self.dag.isValid():raise RuntimeError('Surface removed. Resync objects and UVs.')
        if (self.dag.inclusiveMatrix().det4x4()<0)!=self.mirrored:
            raise RuntimeError('NURBS reflection changed. Resync objects and UVs.')
        plug=old.MFnDependencyNode(self.dag.node()).findPlug('worldSpace',False)
        handle=plug.elementByLogicalIndex(self.dag.instanceNumber()).asMDataHandle()
        world=old.MFnNurbsSurface(handle.asNurbsSurfaceTransformed())
        # A non-null data owner keeps the temporary result out of the DAG.
        owner=old.MFnMeshData().create()
        return owner,old.MFnMesh(world.tesselate(self.params,owner))

    def read_layout(self,fn):
        fn.getVertices(self.counts,self.indices)
        fn.getNormalIds(self.nc,self.nids)
        corners=self.indices.length()
        if (not corners or self.counts.length()!=self.faces or self.nids.length()!=corners
                or corners>self.max_corners):
            raise RuntimeError('Invalid NURBS corner layout: '+self.path)
        def packed(items):
            items.get(self.iptr)
            return ctypes.string_at(int(self.iptr),items.length()*4)
        return packed(self.counts),packed(self.indices),packed(self.nids)

    def sample(self,include_normals):
        owner,fn=self.evaluate()
        if (fn.numVertices()!=self.count or fn.numPolygons()!=self.faces
                or fn.numNormals()!=self.normal_count or self.read_layout(fn)!=self.layout):
            raise RuntimeError('Animated NURBS topology changed. Resync objects and UVs: '+self.path)
        fn.getPoints(self.points,old.MSpace.kObject)
        if self.points.length()!=self.count:raise RuntimeError('Invalid surface coordinates')
        self.points.get(self.ptr)
        pos=ctypes.string_at(int(self.ptr),16*self.count)
        if not include_normals:return pos
        normals=self.normals(fn,old.MSpace.kObject)
        if self.mirrored:
            from array import array
            normals=array('f',(-x for x in memoryview(normals).cast('f'))).tobytes()
        return pos,normals

    def vertices(self):return self.sample(False)
    def positions(self):return self.sample(True)

def attribute(node,attr,fallback):
    plug=node+'.'+attr
    if not mc.objExists(plug):return fallback
    try:
        value=mc.getAttr(plug)
        return list(value[0]) if isinstance(value,list) and value and isinstance(value[0],tuple) else value
    except (RuntimeError,ValueError,TypeError):return fallback

def incoming(plug):
    if not mc.objExists(plug):return []
    return mc.listConnections(plug,s=True,d=False,p=True,skipConversionNodes=True) or []

def image_for(plug,role):
    queue=[(src,False,None) for src in incoming(plug)]
    visited=set()
    while queue and len(visited)<20:
        src,invert,kind=queue.pop(0)
        if src in visited:continue
        visited.add(src)
        node,output=src.split('.',1)
        typ=mc.nodeType(node)
        if typ in ('file','aiImage'):
            raw=attribute(node,'fileTextureName' if typ=='file' else 'filename','')
            if not raw:continue
            raw=os.path.expandvars(raw).replace('<UDIM>','1001').replace('<udim>','1001')
            if not os.path.isabs(raw):
                candidate=mc.workspace(expandName=raw)
                if not os.path.isfile(candidate) and not os.path.dirname(raw):
                    candidate=mc.workspace(expandName='sourceimages/'+raw)
                raw=candidate
            channel={'outColorR':'R','outColorG':'G','outColorB':'B','outAlpha':'A'}.get(output,'RGB')
            if channel=='A' and attribute(node,'alphaIsLuminance',False):channel='RGB'
            cs=str(attribute(node,'colorSpace','')).lower()
            space='Non-Color'
            if role in ('base','emit'):
                if 'acescg' in cs or 'acescg' in raw.lower():space='ACEScg'
                elif 'raw' in cs:space='Non-Color'
                elif 'linear' in cs:space='Linear Rec.709'
                else:space='sRGB'
            return dict(path=os.path.abspath(raw),channel=channel,space=space,invert=invert,kind=kind)
        if typ in ('mesh','transform','time','place2dTexture','expression','animCurveTU'):continue
        if typ=='reverse':invert=not invert
        if typ in ('bump2d','bump3d'):
            kind='normal' if attribute(node,'bumpInterp',0) else 'bump'
        if typ=='aiNormalMap':kind='normal'
        if typ=='aiBump2d':kind='bump'
        attrs={'bump2d':['bumpValue'],'bump3d':['bumpValue'],'reverse':['input'],
               'aiNormalMap':['input'],'aiBump2d':['bumpMap'],'aiColorCorrect':['input'],
               'blendColors':['color1','color2'],'multiplyDivide':['input1','input2']}.get(typ)
        upstream=([p for a in attrs for p in incoming(node+'.'+a)] if attrs else
                  (mc.listConnections(node,s=True,d=False,p=True,skipConversionNodes=True) or []))
        queue.extend((p,invert,kind) for p in upstream)
    return None

def surfaces(sg):
    sockets={'base':('baseColor','color','TEX_color_map'),
             'rough':('specularRoughness','roughness','eccentricity','TEX_roughness_map'),
             'metal':('metalness','metallic','TEX_metallic_map'),
             'normal':('normalCamera','normal','TEX_normal_map'),
             'alpha':('opacity','transparency','TEX_opacity_map'),
             'emit':('emissionColor','incandescence','TEX_emissive_map')}
    shaders=[]
    for attr in ('aiSurfaceShader','ai_surface_shader','surfaceShader'):
        for plug in incoming(sg+'.'+attr):
            n=plug.split('.')[0]
            if n not in shaders and mc.nodeType(n)!='unknown':shaders.append(n)
    d=dict(tint=[.55]*3,rough=.5,metal=0.,alpha=1.,emit=[0.,0.,0.],power=0.,maps={})
    for role,attrs in sockets.items():
        for shader in shaders:
            if role in d['maps']:break
            for a in attrs:
                plug=shader+'.'+a
                if not mc.objExists(plug):continue
                image=image_for(plug,role)
                if image:
                    if a=='transparency':image['invert']=not image['invert']
                    d['maps'][role]=image
                    break
                if role!='normal' and shader==shaders[0]:
                    key='tint' if role=='base' else role
                    value=attribute(shader,a,d[key])
                    if role in ('base','emit'):
                        if isinstance(value,list) and len(value)>=3:d[key]=value[:3]
                    else:
                        if isinstance(value,list):value=value[0]
                        if isinstance(value,(float,int)):d[key]=1-float(value) if a=='transparency' else float(value)
                break
    if shaders:
        if mc.nodeType(shaders[0])=='lambert':
            d['model']='lambert'
            d['diffuse']=float(attribute(shaders[0],'diffuse',.8))
            d['ambient']=attribute(shaders[0],'ambientColor',[0.,0.,0.])
        d['power']=float(attribute(shaders[0],'emission',1. if 'emit' in d['maps'] or any(d['emit']) else 0.))
        mask=image_for(shaders[0]+'.emission','strength')
        if mask:d['maps']['strength']=mask
    return d

def collect(selected):
    nodes=mc.ls(sl=True,l=True,objectsOnly=True) if selected else []
    if selected and not nodes: raise ValueError('Select character geometry or its root group.')
    args=[nodes] if selected else []
    paths=sorted(set(mc.ls(*args,dag=True,allPaths=True,type='mesh',l=True,ni=True,v=True) or []))
    surfaces_to_sample=sorted(set(mc.ls(*args,dag=True,allPaths=True,type='nurbsSurface',l=True,ni=True,v=True) or []))
    if not paths and not surfaces_to_sample:raise ValueError('Choose visible meshes, NURBS surfaces or their group.')
    data=dict(meshes=[],materials={},up=mc.upAxis(q=True,axis=True),
              fps=om.MTime(1,om.MTime.kSeconds).asUnits(om.MTime.uiUnit()),
              playback=[mc.playbackOptions(q=True,min=True),mc.playbackOptions(q=True,max=True)],
              scene=Path(mc.file(q=True,sn=True)).stem or 'Untitled')
    try:data['view']=mc.colorManagementPrefs(q=True,viewTransformName=True) if mc.colorManagementPrefs(q=True,cmEnabled=True) else ''
    except RuntimeError:data['view']=''
    fns=[]
    for path in paths:
        sel=om.MSelectionList();sel.add(path)
        dag=sel.getDagPath(0);fn=om.MFnMesh(dag)
        if not fn.numPolygons:continue
        counts,ids=fn.getVertices()
        uv=[]
        if fn.numUVs:
            u,v=fn.getUVs()
            ucounts,indices=fn.getAssignedUVs()
            j=0
            for ct,num in zip(counts,ucounts):
                if num and num!=ct:raise ValueError('Partial UV face: '+path)
                for i in range(ct):
                    uv.extend((u[indices[j]],v[indices[j]]) if num else (0.,0.))
                    if num:j+=1
        sgs,slots=fn.getConnectedShaders(dag.instanceNumber())
        mats=[om.MFnDependencyNode(s).name() for s in sgs]
        for name in mats:
            if name not in data['materials']:data['materials'][name]=surfaces(name)
        sharp=[fn.getEdgeVertices(i) for i in range(fn.numEdges) if not fn.isEdgeSmooth(i)]
        data['meshes'].append(dict(name=path.split('|')[-2].split(':')[-1],source=path,n=fn.numVertices,
                                   counts=list(counts),faces=list(ids),uv=uv,mats=mats,sharp=sharp,
                                   slots=[max(0,i) for i in slots]))
        sampler=Sampler(path,fn.numVertices,fn.numPolygons)
        sampler.normal_count=fn.numNormals
        normal_ids=fn.getNormalIds()[1]
        if len(normal_ids)!=len(ids) or not sampler.normal_count:
            raise ValueError('Invalid normal layout: '+path)
        data['meshes'][-1].update(normalCount=sampler.normal_count,normalIds=list(normal_ids))
        fns.append(sampler)
    for path in surfaces_to_sample:
        sampler=SurfaceSampler(path)
        desc=sampler.description
        for name in desc['mats']:
            if name not in data['materials']:data['materials'][name]=surfaces(name)
        data['meshes'].append(desc);fns.append(sampler)
    if not fns:raise ValueError('No non-empty meshes or surfaces.')

    return data,fns


def scene_scale():
    # The settings file is local to this Windows user, outside the distributable.
    try:
        scene=os.path.normcase(os.path.abspath(mc.file(q=True,sn=True)))
        config=Path.home()/'Documents'/'Studio Link'/'scales.json'
        for path,value in json.loads(config.read_text(encoding='utf-8-sig')).items():
            if os.path.normcase(os.path.abspath(path))==scene:
                return max(.001,min(1000.,float(value)))
    except (OSError,ValueError,AttributeError,TypeError):pass
    return 1.

class Sender:
    def __init__(self,selected=False,scale=1.):
        self.handle=None;self.bus=None;self.seq=0;self.info_seq=time.time_ns()//2
        self.last_time=None;self.last_pose=None;self.last_check=0;self.last_beat=0
        self.last_sample=0;self.dirty=True
        self.data,self.samplers=collect(selected)
        self.data['scale']=float(scale)
        self.uid=uuid.uuid4().hex
        self.cache=None;self.take=None;self.note='';self.request_stamp=0
        self.control=mmap.mmap(-1,4096,tagname=CHANNEL+self.uid+'_control')
        self.materials=self.data.pop('materials')

        self.size=16+8+sum(s.count*16 for s in self.samplers)
        self.normal_size=16+12*sum(s.normal_count for s in self.samplers)
        self.normal_handle=None
        base=encode(self.data)
        if len(base)>=256*1024**2 or max(self.size,self.normal_size)>=512*1024**2:
            raise ValueError('Select fewer objects for one link.')
        if len(encode(self.materials))>PAGE-4096:
            raise ValueError('Too many materials. Select a smaller group.')
        self.static_size=len(base)
        self.handle=mmap.mmap(-1,len(base)+self.size,tagname=CHANNEL+self.uid)
        self.handle[:len(base)]=base
        # Separate channel keeps the position stream readable by 1.0 previews.
        self.normal_handle=mmap.mmap(-1,self.normal_size,tagname=CHANNEL+self.uid+'_normals')
        self.last_normals=None
        self.feedback=mmap.mmap(-1,4096,tagname=CHANNEL+self.uid+'_ack')
        self.bus=mmap.mmap(-1,PAGE,tagname=CHANNEL)
        previous=read_block(self.bus,0,PAGE)
        if previous:
            old_info=json.loads(previous[1])
            if old_info.get('active') and old_info.get('pid')!=os.getpid() and time.time()-old_info['beat']<4:
                self.bus.close();self.handle.close()
                raise RuntimeError('Another Maya scene is already sending. Stop that link first.')
        try:self.tick(True)
        except Exception:
            self.close();raise

    def announce(self,active):
        if active and self.last_beat:
            latest=read_block(self.bus,0,PAGE)
            if latest and json.loads(latest[1]).get('id')!=self.uid:raise RuntimeError('Another sender owns the link.')
        self.info_seq+=1
        info=dict(id=self.uid,beat=time.time(),active=active,pid=os.getpid(),
                  bakeVersion=1,take=self.take,note=self.note[:250],
                  static=self.static_size,capacity=self.size,normalSize=self.normal_size,materials=self.materials)
        send_block(self.bus,0,PAGE,encode(info),self.info_seq)
    def tick(self,force=False):
        now=time.monotonic()
        if now-self.last_check>1:
            # Detect switched textures and shader connections without copying pixel files.
            updated={sg:surfaces(sg) for sg in self.materials}
            if force or updated!=self.materials:
                self.materials=updated
                self.last_beat=0
            self.last_check=now
        if force or now-self.last_beat>.65:
            self.announce(True);self.last_beat=now
        frame=float(mc.currentTime(q=True))
        if not (force or self.dirty or frame!=self.last_time or now-self.last_sample>.22):return False
        self.dirty=False;self.last_sample=now
        positions,normals=zip(*(s.positions() for s in self.samplers))
        payload=struct.pack('<d',frame)+b''.join(positions)
        normal_bytes=b''.join(normals)
        if not force and self.last_pose==payload and self.last_normals==normal_bytes:return False
        self.last_pose=payload;self.last_time=frame;self.seq+=1
        self.last_normals=normal_bytes
        send_block(self.normal_handle,0,self.normal_size,normal_bytes,self.seq)
        send_block(self.handle,self.static_size,self.size,payload,self.seq)
        return True


    def report(self):
        msg=read_block(self.feedback,0,4096)
        return json.loads(msg[1]) if msg else {}

    def requested(self):
        packet=read_block(self.control,0,4096,self.request_stamp)
        if not packet:return False
        self.request_stamp=packet[0]
        return packet[1]==b'bake'

    def capture(self,progress=None):
        import math
        if self.take:return
        first=math.ceil(mc.playbackOptions(q=True,min=True))
        last=math.floor(mc.playbackOptions(q=True,max=True))
        length=last-first+1
        stride=self.size-24
        if length<1 or length>10000 or length*stride>512*1024**2:
            raise ValueError('Choose 1-10000 whole frames, up to 512 MiB. Shorten the range or select fewer meshes.')
        if mc.play(q=True,state=True):mc.play(state=False)
        original=mc.currentTime(q=True)
        token=uuid.uuid4().hex
        cache=mmap.mmap(-1,stride*length,tagname=CHANNEL+self.uid+token)
        self.note=''
        try:
            try:
                for index,frame in enumerate(range(first,last+1)):
                    if progress:progress(index,length)
                    if index%5==0:self.announce(True)
                    mc.currentTime(frame,edit=True)
                    for sampler in self.samplers:
                        cache.write(sampler.vertices())
            finally:
                mc.currentTime(original,edit=True)
                self.tick(True)
        except Exception:
            cache.close()
            raise
        self.cache=cache
        self.take=dict(token=token,start=first,end=last,restore=original,
                       fps=om.MTime(1,om.MTime.kSeconds).asUnits(om.MTime.uiUnit()))
        self.wait_since=time.monotonic()
        self.announce(True)

    def finished(self):
        if not self.take:return False
        report=self.report()
        if report.get('baked')==self.take['token']:return True
        if report.get('failed')==self.take['token']:
            raise RuntimeError(report.get('issue') or 'Blender could not finish the bake')
        if time.monotonic()-self.wait_since>90:
            raise RuntimeError('No bake confirmation. Check Blender Object Mode and retry.')
        self.announce(True)
        return False

    def release_take(self):
        self.take=None
        if self.cache:self.cache.close();self.cache=None

    def close(self):
        self.release_take()
        if self.control:self.control.close();self.control=None
        if self.bus:
            latest=read_block(self.bus,0,PAGE)
            if latest and json.loads(latest[1]).get('id')==self.uid:self.announce(False)
            self.bus.close();self.bus=None
        if self.handle:self.handle.close();self.handle=None
        if self.feedback:self.feedback.close();self.feedback=None
        if self.normal_handle:self.normal_handle.close();self.normal_handle=None


def show(autostart=False):
    import builtins
    try:
        from PySide2 import QtCore,QtWidgets
        from shiboken2 import wrapInstance
    except ImportError:
        from PySide6 import QtCore,QtWidgets
        from shiboken6 import wrapInstance
    from maya.OpenMayaUI import MQtUtil
    prev=getattr(builtins,'_studio_link_dialog',None)
    if prev:
        try:
            if prev.isVisible():
                prev.raise_();prev.activateWindow()
                if autostart:prev.start()
                return prev
            prev.close()
        except RuntimeError:pass
    class LiveDialog(QtWidgets.QDialog):
        def __init__(self):
            super().__init__(wrapInstance(int(MQtUtil.mainWindow()),QtWidgets.QWidget))
            self.setWindowTitle('Studio Link 1.4  |  Maya to Blender')
            self.setAttribute(QtCore.Qt.WA_DeleteOnClose)
            self.setMinimumWidth(348)
            self.stream=None;self.callbacks=[];self.busy=False
            self.last_ui=0;self.last_tick=0;self.preview=None
            self.timer=QtCore.QTimer(self)
            self.timer.setTimerType(QtCore.Qt.PreciseTimer)
            self.timer.timeout.connect(self.tick)
            layout=QtWidgets.QVBoxLayout(self);layout.setContentsMargins(18,16,18,16);layout.setSpacing(12)
            layout.addWidget(QtWidgets.QLabel('<b>Studio Link</b>   /   Meshes + NURBS + textures'))
            self.scope=QtWidgets.QCheckBox('Only selected meshes, surfaces and groups')
            layout.addWidget(self.scope)
            self.scale=QtWidgets.QDoubleSpinBox()
            self.scale.setDecimals(3);self.scale.setRange(.001,1000.)
            self.scale.setPrefix('Scale   ');self.scale.setSuffix(' x')
            self.scale.setValue(scene_scale())
            self.scene_changed=om.MSceneMessage.addCallback(om.MSceneMessage.kAfterOpen,self.refresh_scene)
            self.scene_new=om.MSceneMessage.addCallback(om.MSceneMessage.kAfterNew,self.refresh_scene)
            self.scale.setToolTip('1 = real-world size. Applies to all linked positions, including movement.')
            layout.addWidget(self.scale)
            self.close_after=False
            self.status=QtWidgets.QLabel('Ready  |  Play or pose in Maya.')
            self.status.setWordWrap(True)
            layout.addWidget(self.status)
            self.start_button=QtWidgets.QPushButton('Start live link')
            self.start_button.setMinimumHeight(34)
            self.start_button.clicked.connect(self.toggle)
            layout.addWidget(self.start_button)
            self.quick=QtWidgets.QPushButton('Stop without bake (last pose only)')
            self.quick.clicked.connect(self.stop)
            self.quick.setEnabled(False)
            layout.addWidget(self.quick)
            self.sync_button=QtWidgets.QPushButton('Resync objects and UVs')
            self.sync_button.clicked.connect(self.rebuild);layout.addWidget(self.sync_button)
            self.open_button=QtWidgets.QPushButton('Open Blender preview')
            self.open_button.clicked.connect(self.open_preview);layout.addWidget(self.open_button)
            self.detail=QtWidgets.QLabel('No rig or cameras sent. Keep this window open.')
            self.detail.setWordWrap(True);layout.addWidget(self.detail)
        def refresh_scene(self,*_):
            self.scale.setValue(scene_scale())
        def rebuild(self,*_):
            self.stop();self.start()
        def toggle(self,*_):
            if self.stream:self.bake_stop()
            else:self.start()
        def bake_stop(self):
            if self.busy or not self.stream or self.stream.take:return
            report=self.stream.report()
            if not report.get('bakeVersion') or time.time()-report['time']>6:
                self.detail.setText('Waiting for Blender. Open a new preview or use Stop without bake.')
                self.close_after=False
                return
            self.busy=True
            self.start_button.setEnabled(False);self.sync_button.setEnabled(False)
            self.quick.setEnabled(False);self.open_button.setEnabled(False)
            self.status.setText('Baking the playback range...');self.status.repaint()
            try:
                dialog=QtWidgets.QProgressDialog('Sampling Maya animation...','Cancel',0,100,self)
                dialog.setWindowModality(QtCore.Qt.WindowModal)
                dialog.setMinimumDuration(300)
                def progress(i,n):
                    if dialog.wasCanceled():raise RuntimeError('Bake cancelled')
                    dialog.setValue(int(i*100/n))
                try:self.stream.capture(progress)
                finally:dialog.close()
                self.detail.setText('Waiting for Blender to finish. Stay in Object Mode.')
                self.quick.setEnabled(True)
            except Exception as exc:
                self.failure(exc)
            finally:self.busy=False
        def failure(self,exc):
            self.close_after=False
            self.stream.release_take()
            self.stream.note=str(exc)[:200]
            self.stream.announce(True)
            for button in (self.quick,self.start_button,self.sync_button,self.open_button):button.setEnabled(True)
            self.detail.setText('Bake failed. '+str(exc))
            self.status.setText('Still live. Retry Bake and stop.')
        def start(self):
            if self.stream:return
            try:
                self.stream=Sender(self.scope.isChecked(),self.scale.value())
                self.quick.setEnabled(True);self.scale.setEnabled(False)
                self.scope.setEnabled(False)
                self.start_button.setText('Bake and stop live link')
                self.start_button.setStyleSheet('background:#236a60;color:white;')
                for fn in self.stream.samplers:
                    nodes=om.MSelectionList();nodes.add(fn.path)
                    self.callbacks.append(om.MNodeMessage.addNodeDirtyCallback(nodes.getDependNode(0),self.dirty))
                for ev in (om.MSceneMessage.kBeforeOpen,om.MSceneMessage.kBeforeNew,om.MSceneMessage.kMayaExiting):
                    self.callbacks.append(om.MSceneMessage.addCallback(ev,self.stop))
                # Coalesce interactive edits on Maya's main thread. A slow fallback
                # also picks up parent transforms that do not dirty the mesh node.
                self.timer.start(33);self.tick()
            except Exception as exc:
                self.stop();self.status.setText(str(exc));traceback.print_exc()
        def dirty(self,*_):
            if self.stream:self.stream.dirty=True
        def tick(self):
            if self.busy or not self.stream:return
            if self.stream.take:
                try:
                    if self.stream.finished():
                        first,last=self.stream.take['start'],self.stream.take['end']
                        close=self.close_after
                        self.stop()
                        self.status.setText('Baked frames %d to %d in Blender.'%(first,last))
                        self.detail.setText('Play in Blender. Save the .blend to keep the animation.')
                        if close:self.close()
                except Exception as exc:self.failure(exc)
                return
            if self.stream.requested():
                self.bake_stop()
                return
            self.busy=True
            try:
                self.stream.tick()
                now=time.monotonic()
                if now-self.last_ui>.25:
                    self.last_ui=now
                    state='Sending'
                    result=read_block(self.stream.feedback,0,4096)
                    if result:
                        report=json.loads(result[1])
                        if time.time()-report['time']<3:
                            state='Linked'
                            self.detail.setText(self.stream.note or report['issue'] or ('Blender received frame %g. Bake before closing.'%report['frame'] if report.get('bakeVersion') else 'Legacy Blender window. Open a 1.3 preview.'))
                        else:self.detail.setText('Waiting for Blender. Use Open Blender preview.')
                    self.status.setText('%s   |   frame %g   |   %d meshes   |   %d maps'%(
                        state,self.stream.last_time,len(self.stream.samplers),sum(len(m['maps']) for m in self.stream.materials.values())))
            except Exception as exc:
                self.stop();self.status.setText(str(exc));traceback.print_exc()
            finally:self.busy=False
        def stop(self,*_):
            self.close_after=False
            self.quick.setEnabled(False);self.scale.setEnabled(True)
            for button in (self.start_button,self.sync_button,self.open_button):button.setEnabled(True)
            self.timer.stop()
            for cb in self.callbacks:
                try:om.MMessage.removeCallback(cb)
                except RuntimeError:pass
            self.callbacks.clear()
            if self.stream:self.stream.close();self.stream=None
            self.start_button.setText('Start live link');self.start_button.setStyleSheet('')
            self.scope.setEnabled(True);self.status.setText('Stopped   |   Blender keeps the last pose.')
        def open_preview(self,*_):
            if not self.stream:self.start()
            if not self.stream:return
            if self.preview and self.preview.poll() is None:
                self.detail.setText('Preview already open. Use N > Studio Link to reconnect.')
                return
            script=Path(__file__).resolve().with_name('studio_link_receiver.py')
            if not script.is_file():
                self.detail.setText('Place both Live scripts in the same folder.');return
            exe=Path(mc.optionVar(q='StudioLinkBlender') if mc.optionVar(exists='StudioLinkBlender')
                     else 'C:/Program Files/Blender Foundation/Blender 5.3/blender.exe')
            if not exe.is_file():
                path=QtWidgets.QFileDialog.getOpenFileName(self,'Choose Blender 5.3','','Blender (blender.exe)')[0]
                if not path:return
                exe=Path(path);mc.optionVar(sv=("StudioLinkBlender",path))
            env=os.environ.copy()
            for k in ('PYTHONHOME','PYTHONPATH','QT_PLUGIN_PATH','QT_QPA_PLATFORM_PLUGIN_PATH'):
                env.pop(k,None)
            try:
                self.preview=subprocess.Popen([str(exe),'--factory-startup','--python',str(script),'--','--studio-preview'],
                                              env=env,cwd=str(exe.parent))
                self.detail.setText('Opening a fresh preview. Play or scrub in Maya.')
            except OSError as exc:self.detail.setText(str(exc))
        def closeEvent(self,e):
            if self.stream and (self.busy or self.stream.take):
                e.ignore();return
            if self.stream:
                rep=self.stream.report()
                if rep.get('bakeVersion') and time.time()-rep['time']<6:
                    e.ignore()
                    self.close_after=True
                    self.bake_stop()
                    return
            for cb in (self.scene_changed,self.scene_new):
                try:om.MMessage.removeCallback(cb)
                except RuntimeError:pass
            self.stop();super().closeEvent(e)
    dialog=LiveDialog()
    builtins._studio_link_dialog=dialog
    dialog.show()
    if autostart:dialog.start()
    return dialog

def install_menu():
    import maya.mel as mel
    main=mel.eval('$tmpStudioLink=$gMainWindow')
    if not main or mc.menu('StudioLinkMenu',exists=True):return
    menu=mc.menu('StudioLinkMenu',label='Studio Link',parent=main,tearOff=True)
    mc.menuItem(parent=menu,label='Maya to Blender...',command=lambda *_:show())
    mc.menuItem(parent=menu,label='Open live preview',command=lambda *_:show(True).open_preview())

def onMayaDroppedPythonFile(*args,**kwargs):
    show()

if __name__=='__main__':show()