# Prism Groups for OrcaSlicer

Turn a curved mesh into regions you can paint with your project filaments. Start with broad groups, refine individual features, and export a painted 3MF copy. The original triangles stay intact.

[Download Prism Groups v0.7.1](https://github.com/tazhis/orca-prism-groups/releases/download/v0.7.1/prism_groups.py) · [Report an issue](https://github.com/tazhis/orca-prism-groups/issues)

| Face groups | Four-color preview |
| --- | --- |
| ![Owl demo split into face groups](owl-groups.png) | ![Owl after assigning four filaments](owl-paint.png) |

The Pocket Owl demo uses separate mesh shells. Connected surfaces rely on curvature and may need manual refinement.

## Try it

1. Install `prism_groups.py` as a local plugin in an OrcaSlicer build with Python plugin support (Python 3.12 or newer).
2. In Prepare, add a mesh and set up the filament slots. Save your project.
3. Open Prism Groups and choose the object. Increase Detail and click **Rebuild groups** to isolate smaller features. Rebuilding resets manual boundaries but preserves paint assignments.
4. Drag to orbit, right-drag to pan, and scroll to zoom. Click a group and Shift-click to include more. Use **Merge selected** or **Split in two**. For a split, click two different faces of one group.
5. Choose a project filament to assign it. **Paint preview** shows assigned colors. Gray indicates untouched faces.
6. Edits autosave locally. Wait for the autosave confirmation before closing Orca. **Save local checkpoint** keeps an independent checkpoint. **Restore groups** loads it.
7. **Save 3MF with groups** writes a separate project even without paint. With assignments the button reads **Save painted 3MF + groups**. Open the displayed path as a project and check filament mapping and Slice Preview before printing.

## Nested face groups

- Select one or more groups and click **Subdivide selected**. Each group is processed independently. Use Detail to adjust local segmentation. A smooth region with no clear boundary uses two distant seeds. Single faces cannot be split further.
- Select a child and repeat to refine it. **Split in two** also creates children.
- **Collapse** restores the whole parent including sibling branches, keeping current colors on individual faces. Manual and automatic merges stay within one parent.
- **Lock selected** prevents edits, including collapse of an ancestor. Unlock protected groups before rebuilding the whole model.
- **Save local checkpoint** stores hierarchy, locks and colors locally. Previous flat checkpoints still load. Prism also embeds the editable tree in exported copies. Reopen the file as a project in Prism Groups. Other tools and ordinary slicer saves may discard custom metadata. Keep the original Prism export.

## Merge small groups

Choose the rule for a single merge pass.

- **Face count** (default) uses up to 3 triangles.
- **Surface area** uses the sum of triangle surface areas in square millimeters after model transforms, independent of camera angle. Start with 5 mm² and adjust for the model. Doubling the model scale multiplies the surface area by four.
- **Both limits** requires a source at or below both thresholds and a target above both. Groups meeting only one threshold are left alone.

The selected area appears beside the face count. Only groups with a direct neighbor exceeding the active limit qualify. The longest total shared boundary wins. A single shared vertex is insufficient. Existing paint or an assigned filament on either group protects it.

- **Highlight** shows candidates in pink. Select a candidate to see the target in mint.
- **Next** focuses a candidate. **Merge picked** applies only selected suggestions.
- **Merge all** applies one pass. **Undo** reverses that pass. A higher threshold can reduce the available targets.
- Use **3D** to reset the camera. Use Save local checkpoint for an explicit checkpoint.

## Scope

Segmentation uses smoothed surface normals, curvature and distance along the mesh. It cannot infer semantic boundaries on smooth surfaces. Separate shells may need manual merging. Make shared instances independent before editing.

Processing stays local and requires no external Python dependencies. Tested on ten meshes in a simulated host, with additional user feedback from OrcaSlicer. Check Slice Preview before printing.


## Dense models

Large meshes now load in batches with progress and a Cancel loading button. An estimate of available memory replaces the fixed one-million-triangle limit. While you orbit, the viewer displays sampled points and restores the full surface when you stop. Export keeps the original triangles. Compact edge indexing reduces memory use during segmentation. Existing group saves remain compatible.

The memory check uses available physical memory where supported and a browser memory estimate. On Windows the plugin reads the system memory counters with GlobalMemoryStatusEx. The estimate cannot guarantee that every file fits. Save the plate before loading a large object. Initial Orca export, some editing operations and final 3MF writing can still take time and cannot be cancelled from the loading panel.

Browser tests covered synthetic curved grids up to 10 million triangles. A separate 3MF round-trip test verified original geometry and unchanged unselected faces on a 1,048,576-triangle grid. These tests used a simulated host. Real-world performance depends on mesh complexity, available memory and the embedded browser.

## Choosing where to save

Each 3MF export opens a Save As dialog. The starting folder is the project folder, or your home folder for an untitled plate. Click **Browse folder** to explore subfolders, use **Parent** to move up, or paste a full folder path. Choose a name and click **Save 3MF**. OrcaSlicer may ask for folder access. If needed, choose **Plugin folder** instead.

Prism adds the .3mf extension and protects existing files. Cancel or press Escape to return to editing. Autosave and **Save local checkpoint** keep working in plugin storage.

## View controls and shortcuts

Prism Paint and Prism Groups use the same controls while the model view is active.

| Action | Mouse or keyboard |
| --- | --- |
| Rotate with any tool | Shift + left drag |
| Pan | Right or middle drag |
| Zoom | Scroll wheel or + / − |
| Reset 3D view | Home |
| Front view | F |
| Return to the default tool | Escape |
| Undo an edit | Ctrl+Z |
| Save a 3MF copy | Ctrl+S |

On macOS, use Command for Undo and Save. While editing a file name, the field keeps its own keyboard controls. Escape in the save dialog cancels the dialog.

Left drag rotates. Shift-click adds or removes a group. Escape returns to Select.

## Maintenance and licensing

GitHub uses `prism_groups.py`. Orca Cloud receives the same file as `prism_groups_any.py`. The publishing workflow only changes the package filename. Install one copy.

Run `python -m unittest discover -s tests` and `python tools/check_core.py` from the repository root. Each plugin remains a standalone script. Pass the path to the other plugin as an argument to the checker to compare the shared functions. Apply common fixes on both sides and verify the same digest before updating both copies of `tests/core.sha256`.

See [LICENSE](LICENSE) and [NOTICE.md](NOTICE.md) for the MIT terms on original Prism code and exceptions for adapted material.
