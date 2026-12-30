# Studio Link for Maya and Blender

Animate a character in Maya, preview it in an existing Blender environment, then bake the motion into a standalone Blender file. Studio Link streams the evaluated meshes and updates their materials. The rig and animation controls stay in Maya.

**[Download the complete package](https://github.com/shalol150/studio-link-maya-blender/releases/latest/download/StudioLink-Windows.zip)** · [Maya package](https://github.com/shalol150/studio-link-maya-blender/releases/latest/download/StudioLink-Maya.zip) · [Blender package](https://github.com/shalol150/studio-link-maya-blender/releases/latest/download/StudioLink-Blender.zip)

## Compatibility

| Component | Tested environment | Included version |
| --- | --- | --- |
| [Maya sender](Maya/StudioLink/scripts/studio_link_maya.py) | Autodesk Maya 2024.2 on Windows | 1.4 |
| [Blender receiver](Blender/studio_link_receiver.py) | Blender 5.3.0 on Windows | 1.3.1 |

Both applications run on the same Windows computer. Studio Link uses local shared memory and supports one Maya sender per Windows session. Keep one Blender receiver connected when baking. The scripts use Python libraries bundled with the host applications.

## Installation

Close both applications and extract the complete ZIP. Use the separate downloads if you only need to update one side.

1. **Maya** — Copy `StudioLink.mod` and the entire `StudioLink` folder from `Maya` to `%USERPROFILE%\Documents\maya\modules\`. Keep the module's `userSetup.py` inside its own scripts folder. It adds the **Studio Link** menu.
2. **Blender** — Copy `Blender\studio_link_receiver.py` into `%APPDATA%\Blender Foundation\Blender\5.3\scripts\startup\`. Create the directory if needed. Blender registers the panel at startup.
3. Launch both applications. In Maya, look for **Studio Link** in the menu bar. In Blender, move the pointer over the 3D Viewport, press **N** and open **Studio Link**.

The second copy of the receiver in the Maya module is intentional. Maya uses it to launch a separate Blender preview. The Blender startup copy supports connecting an existing scene.

## Connect an existing Blender environment

1. Open your environment in Blender. Use **Object Mode**, stop Blender playback and switch to **Material Preview** to see textures.
2. In Maya, choose **Studio Link → Maya to Blender…**. To stream one character, select its mesh group and enable **Only selected meshes, surfaces and groups**. Otherwise the sender includes visible polygon meshes and NURBS surfaces.
3. Choose **Scale** before starting. A value of **1×** preserves physical dimensions. A **10×** multiplier brings a 19 cm character to 1.9 m and scales its motion by the same factor.
4. Click **Start live link** in Maya, then **Connect to Maya** in Blender. Keep the Maya panel open and scrub the Maya timeline. Disable **Follow Maya frame** if you want to keep Blender's timeline independent.

For a separate preview, choose **Open Blender preview** in Maya instead of connecting an existing scene. A dedicated preview adopts Maya's frame rate. An existing Blender scene keeps its own frame rate, render engine and color management.

### Position the character

The new collection contains a circular Empty named `Placement | <scene>`. Its initial pivot is at the bottom center of the mesh with the most vertices in the first received pose.

Click **Select Placement** in the Blender panel. Press **G** to move, **R Z** to turn, or **S** to scale all linked meshes together. **Move to 3D Cursor** places the pivot at the cursor. The character keeps this placement while Maya sends new poses and after baking.

To reuse a placement after reopening the file, select the Empty or one of its meshes before reconnecting to the same Maya scene. Studio Link copies the placement to a new take and hides the old collection when it contains only that link and belongs to one scene. For a bake from version 1.2, select an original unparented mesh and choose **Add Placement to Collection**.

## Keep the animation after disconnecting

**Saving while live captures a single pose.** Use **Bake and disconnect** in Blender or **Bake and stop live link** in Maya to keep the complete animation.

Maya samples each whole frame in its playback range and returns to the original frame. Blender stores the deformation as native absolute shape keys. Wait for **Baked**, play the animation in Blender, then save the `.blend`.

- Match the Blender frame rate to Maya for the intended playback speed in an existing scene. The bake expands the scene range as needed.
- For portable textures, use **File → External Data → Pack Resources** before saving.
- To reuse the result in another file, choose **File → Append**, open the saved file and append the entire `Baked | <scene>` collection.
- **Disconnect without baking** keeps only the last pose. Bake before closing either application or switching Maya scenes.

## NURBS support in Maya sender 1.4

Studio Link converts visible Maya NURBS surfaces into temporary polygon data in memory. It samples the evaluated world-space surface at three uniform intervals per span and sends positions, normals, UVs and the assigned material through the same live and bake paths as polygon meshes. The original rig and construction history stay intact. NURBS control curves are excluded.

Use a single shading group per NURBS surface. For animation, keep the surface topology and mirror direction fixed. Changing the patch layout or trim boundaries may require a resync. If a rig uses multiple materials on one surface, split that surface or supply a polygon proxy for the transfer.

## Transfer details

| Data | Behavior |
| --- | --- |
| Geometry | Fixed-topology polygon meshes, tessellated NURBS surfaces, skin and blend-shape deformation, world-space motion, instances, active UV set, hard edges and per-face materials |
| Shading | Animated face-corner normals during live preview, approximate Lambert and common Standard Surface inputs, local texture refresh |
| Maps | Base color, roughness, metalness, normal or bump, opacity and emission, including packed channels |
| Offline bake | Geometry animation only. Material values and custom normals come from the final live pose. Blender evaluates shading on the deformed mesh. |
| Stays in Maya | Controllers, bones, constraints, editable animation curves, cameras and scripts |

Complex shader networks, displacement, changing topology, animated visibility, image sequences and multiple UDIM tiles are outside this release. Use local textures and tile 1001. Studio lighting and display transforms can affect the appearance.

## Troubleshooting

- **A mesh was removed in Blender.** Version 1.3.1 skips deleted meshes during live updates and baking. Undo restores the mesh. If all meshes were removed, undo or reconnect. Use selection in Maya to exclude meshes across future takes.
- **The character or UVs changed.** Use **Resync objects and UVs** after changing the selection, topology, visible meshes, UVs or material assignments. Keep live mesh topology intact in Blender.
- **Textures are missing.** Check that the original files are accessible, then click **Refresh textures**.
- **The bake is too large.** Each bake supports up to 10,000 whole frames and 512 MiB of sampled positions. Shorten the playback range or stream fewer meshes.
- **The panel still shows an older version.** Restart Blender after replacing the startup script. After updating the Maya module, you can drag `ReloadStudioLink.py` into Maya's viewport to reload the sender and open a new preview. Finish any current bake first.

## Uninstall

Close both applications. Remove only the installed `StudioLink.mod` file and `StudioLink` module directory from Maya's modules folder and `studio_link_receiver.py` from Blender's startup folder. Existing baked shape keys and placement Empties remain usable.