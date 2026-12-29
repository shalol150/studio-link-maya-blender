bl_info={'name':'Studio Link | Maya preview','author':'Studio Link','category':'Animation',
         'version':(1,3,1),'blender':(5,3,0),'location':'3D View > Sidebar > Studio Link'}
import bpy,sys,math,traceback
import numpy as np
from mathutils import Vector,Matrix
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

def material(name,d,m=None):
    if m is None:m=bpy.data.materials.new('Live | '+name.split(':')[-1])
    if not m.use_nodes:m.use_nodes=True
    nodes=m.node_tree.nodes
    nodes.clear()
    link=m.node_tree.links.new
    def node(kind,x,y,label):
        n=nodes.new('ShaderNode'+kind);n.location=(x,y);n.label=label
        return n
    bs=node('BsdfPrincipled',240,340,'Maya surface')
    output=node('OutputMaterial',600,340,'Live output')
    link(bs.outputs[0],output.inputs['Surface'])
    bs.inputs['Base Color'].default_value=(*d['tint'],1)
    bs.inputs['Alpha'].default_value=d['alpha']
    bs.inputs['Roughness'].default_value=d['rough']
    bs.inputs['Metallic'].default_value=d['metal']
    bs.inputs['Emission Color'].default_value=(*d['emit'],1)
    bs.inputs['Emission Strength'].default_value=d['power']
    sockets={'base':'Base Color','rough':'Roughness','metal':'Metallic','normal':'Normal',
             'alpha':'Alpha','emit':'Emission Color','strength':'Emission Strength'}
    for i,(role,params) in enumerate(d['maps'].items()):
        y=700-i*320
        n=node('TexImage',-1100,y,role.title());n.width=260;n['live_role']=role
        channel=params['channel']
        out=n.outputs['Alpha' if channel=='A' else 'Color']
        if channel in ('R','G','B'):
            sep=node('SeparateColor',-765,y,role+' channel')
            link(out,sep.inputs[0]);out=sep.outputs['RGB'.index(channel)]
        if params['invert']:
            inverse=node('Invert',-525,y,'Invert')
            link(out,inverse.inputs['Color']);out=inverse.outputs[0]
        if role=='normal':
            bump=params['kind']=='bump'
            converter=node('Bump' if bump else 'NormalMap',-280,y,'Height' if bump else 'Tangent space')
            if bump:converter.inputs['Distance'].default_value=.001
            link(out,converter.inputs['Height' if bump else 'Color']);out=converter.outputs[0]
        link(out,bs.inputs[sockets[role]])
    if d.get('model')=='lambert':
        # Maya ambient is tinted by the base color. Preserve incandescence
        # separately, and suppress the default dielectric specular highlight.
        bs.label='Maya Lambert'
        bs.inputs['Specular IOR Level'].default_value=0.
        bs.inputs['Roughness'].default_value=0.
        bs.inputs['Metallic'].default_value=0.
        base=bs.inputs['Base Color']
        emission=bs.inputs['Emission Color']
        def factor(label,y):
            n=node('VectorMath',-300,y,label)
            n.operation='MULTIPLY'
            n.name=label
            if base.is_linked:link(base.links[0].from_socket,n.inputs[0])
            else:n.inputs[0].default_value=d['tint']
            return n
        diffuse=factor('Lambert diffuse',850)
        diffuse.inputs[1].default_value=(d['diffuse'],)*3
        ambient=factor('Lambert ambient',590)
        ambient.inputs[1].default_value=d['ambient']
        link(diffuse.outputs[0],base)
        add=node('VectorMath',-30,580,'Ambient + incandescence')
        add.operation='ADD'
        link(ambient.outputs[0],add.inputs[0])
        if emission.is_linked:link(emission.links[0].from_socket,add.inputs[1])
        else:add.inputs[1].default_value=d['emit']
        link(add.outputs[0],emission)
        bs.inputs['Emission Strength'].default_value=1.
    return m

def graph_layout(d):
    return (d.get('model'),{k:(p['channel'],p['kind'],p['invert']) for k,p in d['maps'].items()})

def sync_defaults(m,d):
    if d.get('model')=='lambert':
        nodes=m.node_tree.nodes
        for key,value in [('Lambert ambient',d['ambient']),('Lambert diffuse',(d['diffuse'],)*3)]:
            nodes[key].inputs[0].default_value=d['tint']
            nodes[key].inputs[1].default_value=value
        next(n for n in nodes if n.label=='Ambient + incandescence').inputs[1].default_value=d['emit']
        bs=next(n for n in nodes if n.type=='BSDF_PRINCIPLED')
        bs.inputs['Base Color'].default_value=(*d['tint'],1)
        bs.inputs['Alpha'].default_value=d['alpha']
        return
    bs=next(n for n in m.node_tree.nodes if n.type=='BSDF_PRINCIPLED')
    for role,key in [('rough','Roughness'),('metal','Metallic'),('alpha','Alpha'),('power','Emission Strength')]:
        bs.inputs[key].default_value=d[role]
    bs.inputs['Base Color'].default_value=(*d['tint'],1)
    bs.inputs['Emission Color'].default_value=(*d['emit'],1)

# Maya samples are absolute. The fixed inverse below makes the Empty an
# independent Blender placement, without subtracting motion from each pose.
PIVOT='Studio Link pivot'
SOURCE='Studio Link scene'

def placement(ob):
    if ob is None:return None
    if ob.type=='MESH' and 'Maya source' in ob:ob=ob.parent
    if ob and ob.type=='EMPTY' and PIVOT in ob and SOURCE in ob:return ob

def legacy_group(ob):
    if ob and ob.type=='MESH' and 'Maya source' in ob and not ob.parent:
        matches=[g for g in ob.users_collection
                 if g.name.startswith(('Studio Link | ','Baked | ')) and not g.library]
        if len(matches)==1:return matches[0]

def make_placement(group,objects,scene_name,previous=None,factor=None):
    # Estimate the character base once from the densest mesh, avoiding
    # separate low-poly effects such as cards and backdrop planes.
    if previous:
        root=previous.copy()
        if root.animation_data and root.animation_data.action:
            root.animation_data.action=root.animation_data.action.copy()
        pivot=Vector(previous[PIVOT])
        old_factor=previous.get('Studio Link units')
        if old_factor and factor:pivot*=factor/old_factor
        root.hide_viewport=False
    else:
        body=max(objects,key=lambda ob:len(ob.data.vertices))
        corners=[body.matrix_world @ Vector(v) for v in body.bound_box]
        pivot=sum(corners,Vector())/8
        pivot.z=min(p.z for p in corners)
        height=max(p.z for p in corners)-pivot.z
        root=bpy.data.objects.new('Placement | '+scene_name,None)
        root.empty_display_type='CIRCLE'
        root.empty_display_size=max(.001,height*.26)
        root.show_in_front=True
        root.location=pivot
    group.objects.link(root)
    root[PIVOT]=tuple(pivot)
    root[SOURCE]=scene_name
    if factor:root['Studio Link units']=factor
    for ob in objects:
        ob.parent=root
        ob.matrix_parent_inverse=Matrix.Translation(-pivot)
    return root

def panel_root(context):
    selected=placement(context.active_object)
    if selected and context.active_object.select_get() and selected.visible_get():return selected
    try:
        if link and link.scene==context.scene and link.group:
            root=link.root
            if root and root.name in context.view_layer.objects:return root
    except ReferenceError:pass

def pick_placement(context,root):
    if root.name not in context.view_layer.objects or not root.visible_get() or root.hide_select:
        raise ValueError('Show and unlock the placement collection first.')
    for ob in list(context.selected_objects):ob.select_set(False)
    root.select_set(True)
    context.view_layer.objects.active=root
    if link and link.dedicated and context.area and context.area.type=='VIEW_3D':
        context.space_data.overlay.show_overlays=True
        context.space_data.overlay.show_extras=True

class STUDIOLINK_OT_place(bpy.types.Operator):
    bl_idname='studiolink.placement'
    bl_label='Select Placement'
    bl_description='Select the Blender Empty that positions all linked meshes'
    bl_options={'UNDO'}
    def execute(self,context):
        root=panel_root(context)
        if context.mode!='OBJECT' or not root:return {'CANCELLED'}
        try:pick_placement(context,root)
        except ValueError as exc:
            self.report({'WARNING'},str(exc));return {'CANCELLED'}
        return {'FINISHED'}

class STUDIOLINK_OT_cursor(bpy.types.Operator):
    bl_idname='studiolink.to_cursor'
    bl_label='Move to 3D Cursor'
    bl_description='Move the placement origin to the cursor, keeping rotation and size'
    bl_options={'UNDO'}
    def execute(self,context):
        root=panel_root(context)
        if context.mode!='OBJECT' or not root or not root.is_editable:return {'CANCELLED'}
        loc=context.scene.cursor.location
        if root.parent:
            loc=(root.parent.matrix_world @ root.matrix_parent_inverse).inverted_safe() @ loc
        root.location=loc-root.delta_location
        return {'FINISHED'}

class STUDIOLINK_OT_add_placement(bpy.types.Operator):
    bl_idname='studiolink.add_placement'
    bl_label='Add Placement to Collection'
    bl_description='Parent the imported meshes in this older Studio Link collection to one Empty'
    bl_options={'UNDO'}
    def execute(self,context):
        group=legacy_group(context.active_object)
        if context.mode!='OBJECT' or not group:return {'CANCELLED'}
        objs=[o for o in group.objects if o.type=='MESH' and 'Maya source' in o]
        if any(placement(o) for o in group.objects) or any(o.parent or not o.is_editable or len(o.users_collection)!=1 or o.constraints for o in objs):
            self.report({'WARNING'},'Use a local Studio Link collection without existing parents, constraints or shared objects.')
            return {'CANCELLED'}
        root=make_placement(group,objs,group.name.split(' | ',1)[1])
        context.view_layer.update()
        try:pick_placement(context,root)
        except ValueError as exc:self.report({'WARNING'},str(exc))
        return {'FINISHED'}


def uid(item):
    try:return item.session_uid if item is not None else None
    except ReferenceError:return None

def resolve_id(items,identity):
    if identity is not None:
        return next((it for it in items if it.session_uid==identity),None)

class Receiver:
    def __init__(self):
        self.bus=mmap.mmap(-1,PAGE,tagname=CHANNEL)
        self.handle=None; self.info=None; self.message='Waiting for Maya'
        self.feedback=None;self.last_ack=0;self.dedicated=False
        self.normal_handle=None;self.normal_size=0;self.normal_layout=[]
        self.objects=[]; self.slots={}; self.textures={}
        self.signature=None; self.lastfile=0; self.frame=None
        self.ack=0; self.serial=None; self.updates=0; self.issue=''
        self.root=None;self.previous=None;self.source=None
        self.scene=bpy.context.scene;self.group=None;self.definitions={};self.pool={}
        self.follow=True;self.first_view=True
        self.pending=0;self.baked='';self.failed='';self.factor=.01;self.multiplier=1.

        self.remember()

    def remember(self):
        # Session IDs survive renames and Blender undo/redo. A deleted mesh
        # keeps its slot in the source stream, including vertex/normal offsets.
        self.scene_id=uid(self.scene)
        self.group_id=uid(self.group)
        self.root_id=uid(self.root)
        self.ids=[uid(ob) for ob,n in self.objects]
        self.mat_ids={k:uid(m) for k,m in getattr(self,'mats',{}).items()}
        self.dirty_ids=False
        self.missing=0

    def validate(self):
        history=self.dirty_ids
        self.dirty_ids=False
        if history or uid(self.scene) is None:
            self.scene=resolve_id(bpy.data.scenes,self.scene_id)
        if not self.scene:return
        if history or (self.group is not None and uid(self.group) is None):
            self.group=resolve_id(bpy.data.collections,self.group_id)
        if history or (self.root is not None and uid(self.root) is None):
            self.root=resolve_id(bpy.data.objects,self.root_id)
        if self.previous is not None and uid(self.previous) is None:self.previous=None
        invalid=history or any(ob is not None and uid(ob) is None for ob,n in self.objects)
        if invalid:
            current={ob.session_uid:ob for ob in self.scene.objects}
            # A 1.3 preview upgraded after deletion never recorded that ID.
            # Only rebind an unambiguous restored member of the same group.
            if history and self.group and self.signature and None in self.ids:
                for i,desc in enumerate(json.loads(self.signature)['meshes']):
                    if self.ids[i] is not None:continue
                    matches=[o for o in self.group.objects if o.type=='MESH'
                             and o.get('Maya source')==desc['source']
                             and len(o.data.vertices)==desc['n'] and o.parent==self.root]
                    if len(matches)==1:self.ids[i]=uid(matches[0])
            self.objects=[(current.get(key),n) for key,(_,n) in zip(self.ids,self.objects)]
            self.serial=None
        self.missing=sum(ob is None for ob,n in self.objects)
        if history or invalid or any(uid(m) is None for m in getattr(self,'mats',{}).values()):
            mats={m.session_uid:m for m in bpy.data.materials}
            self.mats={k:mats[key] for k,key in self.mat_ids.items() if key in mats}
            self.slots={(k,node['live_role']):node for k,m in self.mats.items()
                        if m.node_tree for node in m.node_tree.nodes if 'live_role' in node}
            self.textures.clear()
            self.pool={k:v for k,v in self.pool.items() if uid(v[0]) is not None}
            self.lastfile=0

    def accepting(self):
        return self.group is not None and self.missing<len(self.objects)

    def close(self):
        if self.handle:self.handle.close();self.handle=None
        if self.bus:self.bus.close();self.bus=None
        if self.feedback:self.feedback.close();self.feedback=None
        if self.normal_handle:self.normal_handle.close();self.normal_handle=None
        self.info=None;self.ack=0
        self.pending=0
        self.message=self.baked or 'Disconnected | last pose kept'

    def attach(self,info):
        if self.handle:self.handle.close()
        static=info['static'];cap=info['capacity']
        if not (0<static<256*1024**2 and 24<cap<512*1024**2 and uuid.UUID(info['id']).hex==info['id']):
            raise ValueError('Invalid live stream')
        self.handle=mmap.mmap(-1,static+cap,tagname=CHANNEL+info['id'])
        if self.feedback:self.feedback.close()
        self.feedback=mmap.mmap(-1,4096,tagname=CHANNEL+info['id']+'_ack')
        raw=self.handle[:static]
        data=json.loads(raw)
        if cap!=24+16*sum(m['n'] for m in data['meshes']):raise ValueError('Size mismatch')
        if self.normal_handle:self.normal_handle.close();self.normal_handle=None
        self.normal_size=info.get('normalSize',0)
        self.normal_layout=[]
        if self.normal_size:
            total=0
            for desc in data['meshes']:
                count=desc['normalCount']
                ids=np.asarray(desc['normalIds'],dtype=np.int32)
                if len(ids)!=len(desc['faces']) or ids.min()<0 or ids.max()>=count:
                    raise ValueError('Invalid face corner normals')
                self.normal_layout.append((total,ids))
                total+=count
            if self.normal_size!=16+12*total or self.normal_size>=512*1024**2:
                raise ValueError('Invalid normal buffer size')
            self.normal_handle=mmap.mmap(-1,self.normal_size,tagname=CHANNEL+info['id']+'_normals')
        self.up=data['up']
        self.baked='';self.failed='';self.pending=0
        self.multiplier=float(data.get('scale',1.))
        units=self.scene.unit_settings
        self.factor=.01*self.multiplier/(units.scale_length if units.system!='NONE' else 1.)
        self.validate()
        if self.signature!=raw or not self.accepting():
            self.make_scene(data,info['materials'])
            self.signature=raw; self.first_view=True
        self.serial=None;self.lastfile=0
        self.frame=None;self.info=info

    def make_scene(self,data,materials):
        if self.dedicated:
            # Match the closest built-in display transform in new previews only.
            view=data.get('view','').lower()
            if 'aces' in view and 'sdr' in view:
                try:self.scene.view_settings.view_transform='ACES 1.3'
                except (TypeError,ValueError):pass
            elif 'un-tone-mapped' in view or 'untonemapped' in view:
                self.scene.view_settings.view_transform='Standard'
            self.scene.render.fps=round(data['fps'])
            self.scene.render.fps_base=self.scene.render.fps/data['fps']
            self.scene.frame_start=max(0,int(data['playback'][0]))
            self.scene.frame_end=int(data['playback'][1])
        self.source=data['scene']
        # A new take has its own Empty. Reuse the placement of the previous
        # take or a matching, explicitly selected collection after reopening.
        prior=self.root
        if not self.group:
            active=bpy.context.active_object
            chosen=placement(active) if active and active.select_get() else None
            if chosen and chosen.get(SOURCE)==self.source and len(chosen.users_collection)==1:
                candidate=chosen.users_collection[0]
                if (not candidate.library and not candidate.children and candidate.users==1 and
                    all(o==chosen or ('Maya source' in o and o.parent==chosen) for o in candidate.objects)):
                    prior=chosen
                    self.group=candidate
        self.previous=prior if prior and prior.get(SOURCE)==self.source else None
        self.root=None
        if self.group:
            self.group.hide_viewport=True
            self.group.hide_render=True
        self.group=bpy.data.collections.new('Studio Link | '+data['scene'])
        self.scene.collection.children.link(self.group)
        self.objects=[];self.textures={};self.slots={}
        self.definitions=materials;self.pool={}
        self.mats={k:material(k,d) for k,d in materials.items()}
        for k,m in self.mats.items():
            for node in m.node_tree.nodes:
                if 'live_role' in node:self.slots[k,node['live_role']]=node
        for desc in data['meshes']:
            me=bpy.data.meshes.new('Live | '+desc['name'])
            obj=bpy.data.objects.new(me.name,me);self.group.objects.link(obj)
            obj['Maya source']=desc['source']
            me.vertices.add(desc['n'])
            me.loops.add(len(desc['faces']))
            me.polygons.add(len(desc['counts']))
            me.loops.foreach_set('vertex_index',np.asarray(desc['faces'],dtype=np.int32))
            me.polygons.foreach_set('loop_start',np.cumsum([0]+desc['counts'][:-1],dtype=np.int32))
            me.update(calc_edges=True)
            if desc['sharp']:
                sharp={tuple(sorted(pair)) for pair in desc['sharp']}
                for edge in me.edges:
                    if edge.key in sharp:edge.use_edge_sharp=True
            if desc['uv']:
                uv=me.uv_layers.new(name='map1',do_init=False)
                uv.data.foreach_set('uv',np.asarray(desc['uv'],dtype=np.float32))
            for k in desc['mats']:me.materials.append(self.mats[k])
            if desc['slots']:me.polygons.foreach_set('material_index',np.array(desc['slots'],dtype=np.int32))
            me.polygons.foreach_set('use_smooth',np.ones(len(desc['counts']),dtype=bool))
            self.objects.append((obj,desc['n']))
        self.remember()

    def update_shaders(self,definitions):
        # Keep mesh assignments intact when a file or a color changes.
        for k,d in definitions.items():
            old=self.definitions[k]
            if old==d or k not in self.mats:continue
            m=self.mats[k]
            if graph_layout(old)!=graph_layout(d):
                for key in list(self.slots):
                    if key[0]==k:
                        del self.slots[key]
                        self.textures.pop(key,None)
                material(k,d,m)
                for node in m.node_tree.nodes:
                    if 'live_role' in node:self.slots[k,node['live_role']]=node
            else:sync_defaults(m,d)
        self.definitions=definitions;self.lastfile=0

    def refresh(self,force=False):
        if not self.info:return
        now=time.monotonic()
        if not force and now-self.lastfile<.55:return
        self.lastfile=now;errors=[]
        touched=set();needed=set()
        for key,node in self.slots.items():
            k,role=key;d=self.info['materials'][k]
            params=d['maps'][role];path=Path(params['path'])
            try:
                if not path.is_absolute() or path.suffix.lower() not in {'.tif','.tiff','.png','.jpg','.jpeg','.exr','.tga','.bmp','.hdr','.webp','.dds'}:
                    raise ValueError('Unsupported texture '+path.name)
                stat=path.stat()
                poolkey=(str(path),params['space'])
                needed.add(poolkey)
                sig=(str(path),stat.st_mtime_ns,stat.st_size,params['space'])
                if not stat.st_size or time.time_ns()-stat.st_mtime_ns<300000000:continue
                cached=self.pool.get(poolkey)
                if cached and uid(cached[0]) is None:cached=None
                if cached and (cached[1]==sig and not force or poolkey in touched):
                    img=cached[0]
                else:
                    if cached and not cached[0].packed_file:
                        img=cached[0];img.reload()
                    else:
                        img=bpy.data.images.load(str(path),check_existing=False)
                    img.colorspace_settings.name=params['space']
                    img.alpha_mode='CHANNEL_PACKED'
                    self.pool[poolkey]=(img,sig)
                    touched.add(poolkey)
                if node.image!=img:
                    node.image=img
                    node.label=role.title()+'  /  '+img.colorspace_settings.name
                self.textures[key]=sig
            except (OSError,RuntimeError,ValueError) as ex:
                errors.append(path.name or role)
        for k in list(self.pool):
            if uid(self.pool[k][0]) is None:self.pool.pop(k)
            elif k not in needed and not self.pool[k][0].users:
                bpy.data.images.remove(self.pool.pop(k)[0])
        self.issue=('Check textures: '+', '.join(errors)) if errors else ''


    def convert(self,xyz):
        scale=self.factor
        coords=np.empty((len(xyz),3),dtype=np.float32)
        if self.up=='z':coords[:]=xyz[:,:3]*scale
        else:
            coords[:,0]=xyz[:,0]*scale
            coords[:,1]=xyz[:,2]*-scale
            coords[:,2]=xyz[:,1]*scale
        if not np.isfinite(coords).all():raise ValueError('Invalid Maya vertex')
        return coords

    def request_bake(self):
        if not self.info or not self.info.get('bakeVersion') or self.message!='Live':
            raise RuntimeError('Connect to Studio Link in Maya first')
        if bpy.context.mode!='OBJECT' or bpy.app.is_job_running('RENDER'):
            raise RuntimeError('Return to Object Mode and stop rendering')
        self.acknowledge(bakeRequested=True)
        with mmap.mmap(-1,4096,tagname=CHANNEL+self.info['id']+'_control') as buf:
            send_block(buf,0,4096,b'bake',time.time_ns()//2)
        self.pending=time.monotonic()
        self.message='Baking in Maya...'

    def bake(self,take):
        token=take['token']
        first,last=take['start'],take['end']
        count=last-first+1
        total=sum(n for ob,n in self.objects)
        size=total*16*count
        if uuid.UUID(token).hex!=token or not 1<=count<=10000 or size>512*1024**2:
            raise ValueError('Invalid bake size')
        for ob,n in self.objects:
            if ob is None:continue
            if len(ob.data.vertices)!=n or ob.data.shape_keys or ob.data.users!=1:
                raise RuntimeError('Use unedited single-user live meshes for baking')
        # Native absolute shape keys keep deformation inside the .blend. The
        # original pose remains the unanimated basis for a safe rollback.
        touched=[]
        try:
            with mmap.mmap(-1,size,tagname=CHANNEL+self.info['id']+token,access=mmap.ACCESS_READ) as buf:
                for ob,n in self.objects:
                    if ob is None:continue
                    ob.shape_key_add(name='Basis',from_mix=False)
                    touched.append(ob)
                    ob.data.shape_keys.use_relative=False
                for i in range(count):
                    block=buf.read(total*16)
                    coords=self.convert(np.frombuffer(block,dtype='<f4').reshape(-1,4))
                    offset=0
                    for ob,n in self.objects:
                        if ob is None:
                            offset+=n
                            continue
                        key=ob.shape_key_add(name='Maya %d'%(first+i),from_mix=False)
                        key.interpolation='KEY_LINEAR'
                        key.data.foreach_set('co',coords[offset:offset+n].ravel())
                        offset+=n
                for ob,n in self.objects:
                    if ob is None:continue
                    keys=ob.data.shape_keys
                    for frame,idx in [(first,1),(last,count)]:
                        keys.eval_time=keys.key_blocks[idx].frame
                        if not keys.keyframe_insert(data_path='eval_time',frame=frame):
                            raise RuntimeError('Could not key shape time')
                    anim=keys.animation_data
                    for layer in anim.action.layers:
                        for strip in layer.strips:
                            bag=strip.channelbag(anim.action_slot)
                            if bag:
                                for curve in bag.fcurves:
                                    for point in curve.keyframe_points:point.interpolation='LINEAR'
                                    curve.update()
                    ob.data.update()
            if self.dedicated:
                self.scene.frame_start=max(0,first)
                self.scene.frame_end=max(0,last)
                self.scene.render.fps=round(take['fps'])
                self.scene.render.fps_base=self.scene.render.fps/take['fps']
            else:
                self.scene.frame_start=max(0,min(self.scene.frame_start,first))
                self.scene.frame_end=max(self.scene.frame_end,last)
            frame=take['restore']
            self.scene.frame_set(math.floor(frame),subframe=frame-math.floor(frame))
        except Exception:
            for ob in touched:ob.shape_key_clear()
            raise
        self.group.name='Baked | '+self.group.name.removeprefix('Studio Link | ')
        self.signature=None
        self.frame=frame
        self.baked='Baked %d to %d | Save the .blend'%(first,last)
        self.pending=0
        self.acknowledge(baked=token)
        self.close()
        return True

    def acknowledge(self,**extra):
        now=time.monotonic()
        if self.feedback and (extra or (self.message in ('Live','Baking in Maya...') and self.frame is not None and now-self.last_ack>.3)):
            if self.failed:extra.update(failed=self.failed,issue=self.issue)
            extra.setdefault('issue',self.issue[:350])
            payload=encode(dict(time=time.time(),frame=self.frame,meshes=len(self.objects)-self.missing,
                                maps=len(self.textures),bakeVersion=1,updates=self.updates,**extra))
            send_block(self.feedback,0,4096,payload,time.time_ns()//2)
            self.last_ack=now

    def update(self):
        self.validate()
        if self.scene!=bpy.context.scene:
            self.message='Paused | switch back to the linked scene';return False
        if bpy.context.mode!='OBJECT' or bpy.app.is_job_running('RENDER'):
            self.message='Paused | return to Object Mode after render';return False
        new=read_block(self.bus,0,PAGE,self.ack)
        if new:
            stamp,raw=new;info=json.loads(raw)
            if not info['active'] or time.time()-info['beat']>4:
                self.message='Waiting for Maya';return False
            if not self.info or self.info['id']!=info['id']:self.attach(info)
            if self.definitions!=info['materials']:self.update_shaders(info['materials'])
            self.info=info;self.ack=stamp
        if not self.info or time.time()-self.info['beat']>4:
            self.message='Waiting for Maya';return False
        take=self.info.get('take')
        if not self.accepting():
            self.message='No linked meshes | Undo or reconnect'
            if take and self.failed!=take['token']:
                self.failed=take['token']
                self.pending=0
                self.acknowledge(failed=self.failed,issue=self.message)
            return False
        if take and self.failed==take['token']:return False
        if self.pending and (self.info.get('note') or time.monotonic()-self.pending>100):
            self.pending=0
            self.issue=self.info.get('note') or 'Request timed out. Retry from Maya.'
            self.message='Bake cancelled'
            return False
        self.refresh()
        result=read_block(self.handle,self.info['static'],self.info['capacity'],self.serial)
        self.message='Baking in Maya...' if self.pending else 'Live'
        if take and not result and self.frame is not None:
            try:return self.bake(take)
            except Exception as exc:
                traceback.print_exc()
                self.failed=take['token'];self.pending=0;self.issue=str(exc)[:250]
                self.message='Bake failed'
                self.acknowledge(failed=self.failed)
                return False
        if not result:return False
        seq,payload=result
        if len(payload)!=self.info['capacity']-16:raise ValueError('Incomplete pose')
        normals=None
        if self.normal_handle:
            # Never apply a packet from a different pose to this geometry.
            packet=read_block(self.normal_handle,0,self.normal_size)
            if not packet or packet[0]!=seq:return False
            if len(packet[1])!=self.normal_size-16:raise ValueError('Incomplete normals')
            normals=np.frombuffer(packet[1],dtype='<f4').reshape(-1,3)
            if self.up!='z':
                normals=normals[:,[0,2,1]].copy()
                normals[:,1]*=-1
            if not np.isfinite(normals).all():raise ValueError('Invalid normals')
        frame=struct.unpack_from('<d',payload)[0]
        xyz=np.frombuffer(payload,dtype='<f4',offset=8).reshape(-1,4)
        coords=self.convert(xyz)
        if self.follow and frame!=self.frame:
            base=math.floor(frame);self.scene.frame_set(base,subframe=frame-base)
            self.validate()
            if not self.accepting():return False
        offset=0
        for index,(ob,n) in enumerate(self.objects):
            if ob is None:
                offset+=n
                continue
            me=ob.data
            if len(me.vertices)!=n or me.shape_keys:raise RuntimeError('Edited live topology. Restart in a fresh preview.')
            me.vertices.foreach_set('co',coords[offset:offset+n].ravel())
            me.update();offset+=n
            if normals is not None:
                start,ids=self.normal_layout[index]
                corners=normals[start:][ids]
                me.normals_split_custom_set(corners.tolist())
                me.update()
        if self.root is None and self.root_id is None:
            bpy.context.view_layer.update()
            self.root=make_placement(self.group,[ob for ob,n in self.objects if ob is not None],
                                     self.source,self.previous,self.factor)
            self.root_id=uid(self.root)
            previous=self.previous
            self.previous=None
            bpy.context.view_layer.update()
            if previous and placement(bpy.context.active_object)==previous and self.root.visible_get():
                self.root.select_set(True)
                bpy.context.view_layer.objects.active=self.root
        self.frame=frame;self.serial=seq;self.updates+=1
        if self.first_view and self.dedicated and self.root and not bpy.app.background:
            self.first_view=False
            for area in [a for w in bpy.context.window_manager.windows for a in w.screen.areas]:
                if area.type=='VIEW_3D':
                    sp=area.spaces.active
                    transform=self.root.matrix_world @ Matrix.Translation(-Vector(self.root[PIVOT]))
                    sp.region_3d.view_location=transform @ Vector((coords.min(0)+coords.max(0))*.5)
                    sp.region_3d.view_distance=max(.15,float(np.max(np.ptp(coords,axis=0)))*1.55*max(transform.to_scale()))
                    sp.region_3d.view_rotation=Vector((.69,1,-.19)).to_track_quat('-Z','Y')
                    sp.shading.type='MATERIAL'
                    sp.overlay.show_overlays=False
        return True


link=None
error=''
def redraw():
    for win in bpy.context.window_manager.windows:
        for area in win.screen.areas:
            if area.type in ('VIEW_3D','TIMELINE','DOPESHEET_EDITOR'):area.tag_redraw()

def timer():
    global error
    if not link or not link.bus:return None
    try:
        old=(link.message,link.issue,link.missing)
        changed=link.update();link.acknowledge()
        if changed or old!=(link.message,link.issue,link.missing):redraw()
        return .016 if link.message=='Live' else .25
    except Exception as exc:
        traceback.print_exc()
        error=str(exc)[:160]
        link.close();redraw()
        return None

def connect():
    global link,error
    if link:link.validate()
    if not link or (not link.bus and link.scene!=bpy.context.scene):link=Receiver()
    elif not link.bus:link.bus=mmap.mmap(-1,PAGE,tagname=CHANNEL)
    error=''
    link.follow=bpy.context.window_manager.studio_link_follow
    if not bpy.app.timers.is_registered(timer):bpy.app.timers.register(timer,first_interval=.1)

def disconnect():
    if bpy.app.timers.is_registered(timer):bpy.app.timers.unregister(timer)
    if link:link.close()

@bpy.app.handlers.persistent
def on_load(*args):
    global link
    disconnect();link=None


@bpy.app.handlers.persistent
def after_history(*args):
    # Let the main timer rebind once Blender finishes replacing datablocks.
    if link:link.dirty_ids=True

def resume_preview(old):
    """Adopt a disconnected 1.3 preview during an in-session upgrade."""
    global link
    if old is not None and old.signature and uid(old.scene)==uid(bpy.context.scene):
        old.__class__=Receiver
        old.remember()
        old.dirty_ids=True
        old.validate()
        link=old
    connect()

class STUDIOLINK_OT_link(bpy.types.Operator):
    bl_idname='studiolink.connect'
    bl_label='Connect to Maya'
    def execute(self,context):
        if link and link.bus and link.info and link.info.get('bakeVersion') and link.message=='Live':
            try:link.request_bake()
            except RuntimeError as exc:
                self.report({'ERROR'},str(exc));return {'CANCELLED'}
        elif link and link.bus:disconnect()
        else:connect()
        redraw();return {'FINISHED'}

class STUDIOLINK_OT_quick(bpy.types.Operator):
    bl_idname='studiolink.quick_stop'
    bl_label='Disconnect without baking'
    def execute(self,context):
        disconnect();redraw();return {'FINISHED'}

class STUDIOLINK_OT_reload(bpy.types.Operator):
    bl_idname='studiolink.reload'
    bl_label='Refresh textures'
    def execute(self,context):
        if link and link.info:link.validate();link.refresh(True);redraw()
        return {'FINISHED'}

class STUDIOLINK_PT_panel(bpy.types.Panel):
    bl_space_type='VIEW_3D'
    bl_region_type='UI'
    bl_category='Studio Link'
    bl_label='Studio Link 1.3.1'
    def draw(self,context):
        layout=self.layout;on=bool(link and link.bus)
        can_bake=on and link.info and link.info.get('bakeVersion') and link.message=='Live'
        if on and link.pending:layout.label(text='Waiting for bake...',icon='TIME')
        else:
            label='Bake and disconnect' if can_bake else ('Disconnect (pose only)' if on else 'Connect to Maya')
            layout.operator('studiolink.connect',text=label,icon='UNLINKED' if on else 'LINKED')
        if can_bake or (on and link.pending):layout.operator('studiolink.quick_stop')
        layout.prop(context.window_manager,'studio_link_follow',text='Follow Maya frame')
        if context.mode=='OBJECT':
            root=panel_root(context)
            if legacy_group(context.active_object):
                layout.operator('studiolink.add_placement',icon='EMPTY_DATA')
            if root:
                box=layout.box()
                box.label(text=root.name,icon='EMPTY_DATA')
                box.operator('studiolink.placement',icon='RESTRICT_SELECT_OFF')
                edit=box.column(align=True)
                edit.enabled=root.is_editable
                edit.operator('studiolink.to_cursor',icon='PIVOT_CURSOR')
                edit.prop(root,'location',text='Location')
                rot={'QUATERNION':'rotation_quaternion','AXIS_ANGLE':'rotation_axis_angle'}.get(root.rotation_mode,'rotation_euler')
                edit.prop(root,rot,text='Rotation')
                edit.prop(root,'scale',text='Scale')
            elif not on:layout.label(text='Select a linked mesh for placement.')
        if error:layout.label(text=error,icon='ERROR')
        if link:
            layout.label(text=link.message,icon='PLAY' if on else 'PAUSE')
            if link.frame is not None:
                layout.label(text='Frame %g    |    %d meshes'%(link.frame,len(link.objects)-link.missing))
                if link.missing:layout.label(text='%d removed from link'%link.missing)
                layout.label(text='%d / %d textures'%(len(link.textures),len(link.slots)))
            if link.info:
                layout.label(text=('Scale %g x'%link.multiplier) if link.info.get('bakeVersion') else 'Legacy sender | reload Maya link')
            if link.issue:layout.label(text=link.issue,icon='ERROR')
            if on:layout.operator('studiolink.reload',icon='FILE_REFRESH')
        if on:layout.label(text='Bake the full Maya playback range.')

classes=(STUDIOLINK_OT_place,STUDIOLINK_OT_cursor,STUDIOLINK_OT_add_placement,STUDIOLINK_OT_link,STUDIOLINK_OT_quick,STUDIOLINK_OT_reload,STUDIOLINK_PT_panel)
def follow_changed(self,context):
    if link:link.follow=self.studio_link_follow;link.serial=None;link.frame=None
def register():
    for cls in classes:bpy.utils.register_class(cls)
    bpy.types.WindowManager.studio_link_follow=bpy.props.BoolProperty(default=True,update=follow_changed)
    bpy.app.handlers.load_pre.append(on_load)
    bpy.app.handlers.undo_post.append(after_history)
    bpy.app.handlers.redo_post.append(after_history)
def unregister():
    on_load()
    if on_load in bpy.app.handlers.load_pre:bpy.app.handlers.load_pre.remove(on_load)
    for handlers in (bpy.app.handlers.undo_post,bpy.app.handlers.redo_post):
        if after_history in handlers:handlers.remove(after_history)
    del bpy.types.WindowManager.studio_link_follow
    for cls in reversed(classes):bpy.utils.unregister_class(cls)

if __name__=='__main__':
    new_preview='--studio-preview' in sys.argv and '--factory-startup' in sys.argv
    if new_preview:
        bpy.ops.wm.read_factory_settings(use_empty=True)
        bpy.context.scene.name='Studio Link 1.3.1 | Maya preview'
    if not hasattr(bpy.types,'STUDIOLINK_PT_panel'):register()
    if new_preview:
        connect()
        link.dedicated=True