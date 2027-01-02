# Getting started

## Create an account

1. Open [corridorkey.cloud](https://corridorkey.cloud/signup).
2. Enter your name, email and password. The other fields are optional.
3. Tick the box to agree not to redistribute content processed through the platform.
4. Choose **Create account**.
5. Open the email we send you and click the confirmation link.

The email did not arrive? Check your spam folder, then choose **Resend confirmation email** on the **Confirm your email** page.

If you forget your password, enter your email on the login page and choose **Forgot password?**.

## Upload a shot

You can upload:

- a video: MP4, MOV, AVI, MKV, MXF, WebM or M4V
- image frames: PNG, JPG or EXR, as separate files or in a ZIP

Video files have limits for size, frame rate and length that depend on your account. See [Limits per account](credits.md#limits-per-account).

1. Open **Clips**.
2. Drag your files onto the page, or choose **Upload**.
3. Choose a project, or name a new one. A project is a folder for your clips. You can also pick a folder inside it.
4. Choose **Upload**.

For a video, the server first splits it into frames. This is on by default. The setting is **Settings** > **Extract frames on upload**.

## Key it

1. Open the clip.
2. Check the settings on the right. The defaults are a good start. [The clip page](clip-page.md) explains each one.
3. Look at the line above the button. It shows the price in GPU minutes and how much you have left.
4. Choose **Run pipeline** or **Run inference**. "Inference" means running the model on your frames.

The next available GPU takes the job. Follow it on the **Jobs** page, where you can also cancel it. You can close the browser while you wait.

## Download

1. Open the clip.
2. Choose **Download EXR**. This is a ZIP of the **Processed** pass: the keyed foreground with alpha.
3. For other passes, open **More actions** (the three dots) and pick one under **Download**.

Download your results soon. The site [deletes them after a while](credits.md#how-long-clips-are-kept).
