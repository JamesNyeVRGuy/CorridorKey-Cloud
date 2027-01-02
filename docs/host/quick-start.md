# Quick start

1. Get the code:

    ```bash
    git clone https://github.com/JamesNyeVRGuy/CorridorKey-Cloud.git
    cd CorridorKey-Cloud/deploy
    ```

2. Create your settings file and the passwords and keys:

    ```bash
    cp .env.example .env
    sh scripts/generate-keys.sh --update-env
    ```

3. Edit `.env`. At least:

    - set `CK_AUTH_ENABLED=true`, so that people must sign in
    - set `SITE_URL` to the address people will use
    - set your [email settings](https-email.md#email). The example file names the mail server of the public site. Replace it. Without email, set `CK_REQUIRE_EMAIL_CONFIRMATION=false`.

4. If the server's own GPU should key clips, download the model files. The script needs Python with the `huggingface_hub` package. From the `deploy` folder:

    ```bash
    python ../scripts/download_weights.py --package_root .
    ```

    This fills `deploy/weights` and `deploy/vfms`, where the server looks for them.

5. Close the ports that must not be public. See [Ports](https-email.md#ports).

6. Start everything:

    ```bash
    ./prod-up.sh
    ```

7. Create the first admin. Always give your own password, because the script has a default one:

    ```bash
    ./create-admin.sh admin@example.com 'a-long-password'
    ```

The site is then on port 3000.

## Development

To change the code, use [`develop/`](https://github.com/JamesNyeVRGuy/CorridorKey-Cloud/blob/main/develop/README.md) instead. It reloads as you edit.
