# The clip page

The clip page has a viewer on the left and the settings on the right.

![The settings panel of a clip, with sections for presets, time awareness, frame range, alpha hint, despill, linear and output](../images/inspector.webp){ width="380" }

## Presets

A preset is a saved set of settings.

- **Load** applies the chosen preset.
- **Save current as preset** stores your current settings under a name.
- **Rename** and **Delete** manage the chosen preset.

A preset does not store the frame range or the alpha hint, because those belong to one clip. To have a preset load by itself, open **Settings** > **Default parameters**, choose it and select **Set default**.

## Time awareness

The model looks at neighbouring frames to keep the matte steady. **Window** sets how many.

- **Auto** picks the best fit for the node. Use it unless you have a reason not to.
- **Short**, **Medium** and **Long**: longer gives steadier mattes but needs more GPU memory.

## Frame range

**All frames** is on by default. Turn it off to key only a part of the clip.

1. Set **In** and **Out**, or move to a frame in the viewer and press ++i++ for in or ++o++ for out.
2. Press ++alt+x++ to clear both.

The range includes both ends. Output files keep the frame numbers of the source. You only pay for the frames you select, so a short range is a cheap way to test settings.

## Alpha hint

A matte is a black and white image that says what to keep. An alpha hint is a rough matte that you make yourself to guide the model. The model does not need one.

You can paint a hint on the page, or upload one.

To upload:

1. Choose **Upload** and pick a matte image for the first frame, or a full matte sequence (a video or a ZIP of frames). It must have the same resolution as the clip.
2. Turn on **Use alpha hint**.

| Setting | What it does |
|---|---|
| **Strength** | How strongly the model trusts your hint. |
| **Carry forward** | Reuses the model's own matte as the hint for later frames. |
| **Carried** | How strongly the model trusts that carried matte. |

A single image applies to the first frame that is keyed. A sequence must have as many frames as the clip, or as the selected range.

### Mark the subject on the first frame

This helps when a shot has more than one possible subject.

1. Choose **Mark subject on first frame**. The first frame that will be keyed opens.
2. Paint over what you want to keep, with a mouse or a finger. **Erase**, **Undo** and **Clear** fix mistakes. A rough shape is enough.
3. Choose **Use as hint**. The hint is saved and switched on.

If the clip already has an image hint, you can paint on top of it. Painting replaces a full matte sequence, and you are asked first.

The hint belongs to the first frame that is keyed. If you change the in point later, mark the subject again. The page warns you about this only in the browser you painted in.

Painting does not work yet on videos that are stored sideways, as some phone videos are. Export the video upright and upload it again.

The model can lose track on long or crowded shots, or when the subject is blocked. A full matte sequence works better there.

## Despill

Spill is green light reflected onto your subject. **Strength** sets how much of it is removed. 1 removes it fully. Lower values keep more of the original color.

## Linear

Scene-linear means that pixel values are proportional to light, as in most EXR plates. **Input is linear** is only available for EXR sequences. Turn it on for scene-linear plates. Leave it off for images that already look right on a normal screen.

When it is on, **Brightness**, **Contrast** and **Pivot** adjust what the model sees. Use them if a plate is very dark or flat. They do not change the exposure of your output. **Pivot** is the value that contrast scales around; 0.18 is mid grey.

The model reads video, PNG and JPG files as sRGB. Convert log footage before you upload it.

## Output

Turn each pass on or off, and choose **EXR** or **PNG** for it. **Comp** (PNG) and **Processed** (EXR) are on by default.

**EXR depth** sets the number format of EXR files. **Half** (16-bit float) is enough for mattes and comps. **Float** (32-bit) keeps full precision at twice the size.

## Run again

**Re-run** keys the clip again with the current settings. The new frames replace the old ones, and you pay for them again.

## Compare in the viewer

Use the menu under the viewer to pick a pass: **Input**, **Alpha hint**, **FG**, **Matte**, **Comp** or **Processed**.

- **Single view** shows one pass.
- **Wipe compare** (++w++) shows two passes with a divider that you drag.
- **Side by side compare** shows two passes next to each other.

Pick the passes as A and B, and use **Swap A and B** to exchange them.

Other viewer tools:

- **Preview video** plays the pass as a video.
- **View options** sets the background (checkerboard, black, white or green, ++b++), an RGB histogram (++h++) and onion skin (++n++), which overlays the frames before and after.
- The zoom menu offers Fit, 200% and 400%, and **Full resolution** (++f++).
- The arrow keys step through frames. ++home++ and ++end++ jump to the first and last.

## Which pass to use

| Pass | Contents | Use it for |
|---|---|---|
| **Processed** | Foreground with spill removed, plus alpha | Most compositing. One file holds everything. |
| **Foreground** | The model's foreground color, before despill. No alpha. | Your own despill or color work, together with **Matte**. |
| **Matte** | The alpha channel only | A matte in your own setup. |
| **Comp** | The result over a checkerboard | Checking the key. Do not composite with it. |

Two facts matter in any compositing program:

- **Color in EXR files is scene-linear.** PNG files are converted to sRGB and are 8-bit.
- **Alpha in Processed is straight (unpremultiplied).** The color is not yet multiplied by the alpha. Premultiply it before you place it over a background, or you get bright or colored edges.

**Despill** changes **Processed** and **Comp**, not **Foreground**.

The steps below are short pointers. Menu names can differ between versions of these programs.

=== "Nuke"

    1. Read the **Processed** EXR sequence with a Read node.
    2. Add a Premult node after it.
    3. Merge it over your background.

=== "After Effects"

    1. Import the **Processed** sequence.
    2. In Interpret Footage, set the alpha to **Straight - Unmatted**.
    3. Work in a 32 bits per channel project with a linear working space, or convert the footage from linear.

=== "DaVinci Resolve"

    1. Import the **Processed** sequence.
    2. Set the alpha mode of the clip to straight, or in Fusion add an Alpha Multiply node.
    3. Set the input color space of the clip to linear.
