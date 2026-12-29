"""Drop into Maya 2024 to load the installed Studio Link update without reopening the scene."""
def onMayaDroppedPythonFile(*args,**kwargs):
    import builtins
    import importlib
    import studio_link_maya
    import maya.cmds as mc
    previous=getattr(builtins,'_studio_link_dialog',None)
    selection=False
    if previous:
        try:
            selection=previous.scope.isChecked()
            if getattr(getattr(previous,'stream',None),'take',None):
                previous.detail.setText('Finish the current bake before reloading.')
                return
            previous.stop()
            previous.close()
        except RuntimeError:
            pass
    importlib.invalidate_caches()
    module=importlib.reload(studio_link_maya)
    module.install_menu()
    dialog=module.show()
    dialog.scope.setChecked(selection)
    if selection and not mc.ls(sl=True):
        dialog.status.setText('Select your original group, then click Open Blender preview.')
        return
    dialog.open_preview()