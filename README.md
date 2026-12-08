War Thunder Skin Studio
  Overview
    You extract the actual 3D model from the game files using Dagor Asset Explorer, position the character onto the vehicle in Blender, and then use the WT Skin Studio add-on to export the result into the specific texture       files that the game recognizes. The outcome is a fixed, Gaijin-standard camouflage (consisting of `set_tex` and `camo_skin_tex`) that remains compatible with in-game decals.
    This workflow has been tested using my specific `type_90b_0.obj` file and template: the "Auto-Match" feature successfully aligned 105 components based on their names in approximately 2 seconds.
    Tools:
      - War Thunder: Create skin templates, view skins in the hangar
      - Dagor Asset Explorer: Export model including material and texture names
      - Blender 5.2 LTS: Painting and baking skins
      - wt_skin_studio.zip: Add-on WT Skin Studio
    Workflow:
      1.  Create a camo template in-game.
      2.  Export the model using Dagor Asset Explorer.
      3.  Install the add-on and import the OBJ file into Blender.
      4.  Auto-Match: assign each component to its corresponding texture skin.
      5.  Change the background color.
      6.  Apply characters/decals using a projector.
      7.  Export the skin, preview it in-game, and upload it to WT Live if desired.
  Step 1: Create a camo template in-game
    The template is the original set of textures the game exports for you to edit; the add-on uses it to determine which files to overwrite.
    You MIGHT have to click the create camouflage example button.
  Step 2: Export the model using Dagor Asset Explorer
    Dagor Asset Explorer reads the game files directly and exports the LOD0 model as OBJ, along with a .mtl file and .dds textures. 
      1. Download the zip from the repo’s Releases section, extract it, and run the .exe file.
      2. File → Openasset folder… → select \War Thunder. The console window will log data loading; wait for it to stop.
      3. Type into the search box, then open res → air/tanks → ...
      4. Select Dynamic model type. Do not select _dmg , _xray.
      5. ExportasOBJ, with the texture export option enabled in Options.
      The output is:
          .obj : model, units in meters.
          .mtl : list of materials and their textures.
          textures : .dds textures for all parts, including parts not covered by the skin such as tracks, light lenses, and grilles.
      Extracting assets from game files may violate Gaijin’s EULA. Use the model only to make your own skin; do not share or sell the model files.
  Step 3: Install the add-on and import the model
      Install WT Skin Studio (1.6)
        1. Blender → Edit → Preferences → Get Extensions → dropdown arrow in the upper-right corner → Install from Disk → select wt_skin_studio.zip . No need to extract it; the new version will overwrite the old one.
        2. Inthe3Dviewport, press N to open the sidebar → WT Skin tab, which has 5 panels numbered in the order of the following steps.
      Import model
        1. Open a new  Blenderfile (File → New → General), delete the default cube (click it, then press X).
        2. File → Import → Wavefront (.obj) → select _0.obj.
        3. In the options column on the right: under Geometry, enable Split by Group; under Transform, keep Scale = 1 because the file is already measured in meters.
        4. Click Import. You will have about 100 objects named after parts such as @root (hull), bone_turret, gun_barrel, ex_armor_l_01, turret_net .
  Step 4: Prepare the model and Auto-Match
      After this step, all skin parts using the template texture can be edited, and anything you paint in 3D will be written correctly to the game file.
        Panel 1: Prepare Model
          1. ClickFix Normals. Some faces in the game model are flipped inward; if not fixed, the decal will appear in the preview but Apply will write nothing.
        Panel 2: Template
          1. Click the folder icon → select template_... → Load Template.
          2. Click Auto-Match Textures. The add-on separates objects using multiple materials into parts, then assigns each part to the texture with the same name.
          3. The status bar will show something like Matched 105 objects (105 byname), 24left unchanged, split 12 multi-material objects.
        Parts that retain their original material are not part of the skin, and that is correct:
        After Auto-Match, the armor has been separated and assigned the correct texture. If the netting obstructs your view, select it and press H to hide it.
        Inspect visually. In Material Preview, rotate around the vehicle: the hull, turret, and barrel should show the template’s rusty texture, with continuouspanel lines. 
        If any area looks fragmented, select that part → Flip UV. To manually assign a part to a texture, select it → Assign Texture to Selected.
        Exclude parts from the skin. Starting with version 1.6, Auto-Match compares exact color texture filenames (e.g. j_35_c ), so the cockpit, seats,
        bomb bay, pylons, and weapons that use their own textures
        ( j_35_interior_c , seat_… , j_35_bomb_bay_c …) are no longer mistakenly assigned to the skin. If
        there are still parts you don’t want painted, select them → Exclude Selected: the part reverts to its original material, decals and patterns skip it,
        and the next Auto-Match will leave it alone too. To start over, click Reset Matching and then Auto-Match again; files matched with versions older
        than 1.6 do not retain the original materials, so reimport the model for those files.
        Aircraft exported from the DEV client. The jet_flame , jet_flame1, and gunfire meshes are afterburner and muzzle-flash effects, appearing as large
        planes behind the aircraft. Import with Split by Group, then delete them before Auto-Match.

  Step 5: Change the base color (panel 3)
        Set the base color first, because Recolor Base repaints the entire texture and erases anything applied beforehand. It preserves the panel lines,
        rivets, and grime from the original texture, so the vehicle still looks like real metal.
        1. BaseColor: choose a color. For itasha, a white, light gray, or character-inspired pastel base makes the artwork stand out best.
        2. KeepDetail: 0 means flat paint; 1 preserves all original detail. Start at 0.8.
        3. ApplyTo=All textures → Recolor Base. With 7 textures (4096 px body), it takes a few seconds.
        4. Ifyoudon’t like it, click Undo Last Edit in panel 4; click again to redo.

  Hand-paint stripes and borders. Select a part → switch Object Mode to Texture Paint → paint directly on the model. In this mode, Ctrl+Z undoes
  a brushstroke. When saving, if Blender asks about modified images, choose to save all images.
  Revert to Template restores the selected texture to the game’s exact original.
        Camo base: digital, blotch, splinter, tiger
        Instead of a single color, panel 3 can cover the whole vehicle with a camo pattern. The pattern is mapped to the vehicle’s actual 3D position, so
        it flows seamlessly from the hull to the turret, across the side skirts, and over all UV seams.
            1. At thetopof panel 3, switch Base from Solid to Pattern.
            2. Pattern: Digital (PLA, MARPAT-style pixel blocks), Blotch (soft woodland-style patches), Splinter (angular patches), or Tiger Stripes.
            3. Colours: choose a preset (PLA Ocean Digital for blue naval camo, PLA Woodland, PLA Desert, Urban Grey, Winter) or Custom and select 2–4 colors yourself.
            4. Pixel /Detail Size: the size of one pixel cell (Digital) or patch (other styles). About 0.10–0.15 m for digital, 0.2–0.4 m for other styles.
            Variation randomizes the layout.
            5. ClickApply Pattern. Like Recolor, it repaints the entire texture, so do this before applying decals. If you don’t like it, click Undo Last 
            Edit, change Variation, and apply again.
            Step 6: Apply the anime character (panel 4)
            A projector is like a slide projector: it projects the character image onto surfaces inside its box that face it. Preview it directly on the model, and
            when satisfied, click Apply to permanently write it to the texture. Only surfaces inside the box and facing the projector receive the image how the projector selects surfaces to receive the image
            The image projects through every surface inside the box that faces the projector. The other side does not receive the image directly, but MIGHT still
            shows a mirrored version because it shares the texture.
            Apply the character to the right side:
                  1. Decal Image→Open→select the PNG file.
                  2. PressNumpad3to look straight at the right side, then Numpad 5 for orthographic view. Looking straight on prevents the character
                  from appearing distorted.
                  3. Shift+right-click the side skirt where you want the character’s center. The 3D cursor will jump there.
                  4. Click Projector From View. The image appears semi-transparent, facing you, and thanks to Live Preview, the character is already shown on the vehicle.
                  5. Adjust the projector (already selected):
                  6. Opacity controls the image’s intensity. Keep Detail 0.6 lets panel lines show through the image like real paint; 0 gives a clean
                  sticker-like image.
                  7. ClickApply Decal and wait a few seconds for it to bake. If you don’t like it, use Undo Last Edit.
                  Limit the projection area. The image passes through everything in the box, so both the side skirt and the body behind it receive the image; surfaces
                  facing the opposite direction (the other side) are ignored. To limit the area:
                  Hidden parts won’t receive the image: select → H → Apply → Alt+H to show them again.
                  Apply To = Selected parts projects only onto the currently selected parts.
                  Shared-texture areas and one-sided decals. The game reuses the same texture region for multiple surfaces: mirrored sides, all wheels, and
                  identical armor plates. Decals applied to these areas appear on every surface that shares the texture, including the other side (flipped horizontally).
            Two options in panel 4 handle this:
            ShowShared Areas: highlights shared areas in red directly on the model (takes a few seconds). Areas that aren’t red are unique; images
            or text placed there appear only once.
            Protect Shared Areas: when enabled before Apply, the add-on writes only to unique areas and skips the red areas. The image will appear
            on only one side, but any portion over a red area will be cut off.
            If Protect is off and you still Apply to a red area, the status bar warns what percentage of the image lies on a shared area.
            Blender’s paintbrush only allows freehand drawing. For crisp shapes, the add-on generates them as images, then you place them with the
            projector like a figure, so you can still preview, rotate, scale, and use Protect.
            1. Inpanel4, under Shape, select a shape: Rectangle, Circle / Ellipse, Triangle, Chevron, Arrow, Star, Diamond, or Diagonal Stripes.
            2. ChooseColor. Diagonal Stripes has a second color; set its alpha to 0 if you want the gaps between stripes to be transparent.
            3. Width: Height sets the shape’s proportions: 1 for a square or circle; 6 or more for a long stripe. Corner rounds the corners, Outline
            Only draws just the outline, and Thickness sets the outline width, chevron width, and arrow width.
            4. ClickMakeShape. Theshape becomes the current Decal Image, and the existing projector immediately switches to the new shape.
            5. Place it using Projector From View or G, R, S as with a figure. Set Keep Detail to about 0.3 if you want the shape to look like flat
            paint.
            6. ApplyDecal. Change the color or proportions, then click Make Shape again to create the next shape.

  Step 7: Export the skin and view it in-game
            One click on Export Skin produces a skin that works immediately: 7 .tga files with fully white alpha,
            along with .blk file, which uses set_tex with param:t=“camo_skin_tex” .
            Panel 5: Export
            1. Leave the Export Folder field blank; this means it will write directly. The original was backed up in step 4.
            2. Click Export Skin.
            3. In-game, open Customization, click the button to refresh the custom camo list, then select the skin. No need to
            exit the game. 
