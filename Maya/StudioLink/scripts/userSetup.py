# Module-local startup. Do not start sharing or open any files on launch.
def _studio_link_startup():
    import maya.cmds as cmds
    if not cmds.about(batch=True):
        import maya.utils
        def install():
            import studio_link_maya
            studio_link_maya.install_menu()
        maya.utils.executeDeferred(install)
_studio_link_startup()
del _studio_link_startup

