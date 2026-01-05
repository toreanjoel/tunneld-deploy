
# GitHub Webhook Auto-Deployer

Listens for GitHub webhooks to automate a build and deploy process on a Raspberry Pi.

## Prerequisites

1.  `python3` and `git` are installed.
2.  The `pi` user exists and has the required permissions.
3.  The following directories exist and are owned by the `pi` user:
    - `/home/pi/tunneld` (Source code repo)
    - `/home/pi/tunneld_build` (Build artifact directory)
    - `/home/pi/tunneld-installer` (Installer repo)

## 1. Installation

Place `deployer.py` and `deployer.service` in `/home/pi/deploy-script/`.

```bash
# Run on your Pi
mkdir /home/pi/deploy-script
chown pi:pi /home/pi/deploy-script
# Run on your local machine to copy files
scp deployer.py deployer.service pi@<your-pi-ip>:/home/pi/deploy-script/
```

## 2. Configuration

### Set Environment Secrets

Create an environment file to securely store your GitHub webhook secret.

```bash
# On your Pi, create and edit the file
sudo nano /etc/systemd/system/deployer.env
```

Add the following, then save and exit. The `GITHUB_WEBHOOK_SECRET` should be a long, random string.

```ini
GITHUB_WEBHOOK_SECRET=your_super_secret_string
DEPLOY_PORT=8080
```

Secure the file and tell the service to use it by uncommenting the `EnvironmentFile` line in `deployer.service`.

```bash
sudo chmod 600 /etc/systemd/system/deployer.env
# Uncomment the line in the service file
sudo sed -i 's/^#EnvironmentFile/EnvironmentFile/' /home/pi/deploy-script/deployer.service
```

### Create Log File

```bash
sudo touch /var/log/deployer.log
sudo chown pi:pi /var/log/deployer.log
```

## 3. Run as a Service

Install, enable, and start the systemd service.

```bash
sudo cp /home/pi/deploy-script/deployer.service /etc/systemd/system/
sudo systemctl daemon-reload
sudo systemctl enable deployer.service
sudo systemctl start deployer.service
```

### Check Status and Logs

```bash
# Check service status
sudo systemctl status deployer.service

# View live logs
tail -f /var/log/deployer.log
```

## 4. GitHub Webhook Setup

In your GitHub repository settings, go to **Webhooks** and add a new webhook.

-   **Payload URL**: `http://<your-public-ip>:8080/build` (The port must match `DEPLOY_PORT`).
-   **Content type**: `application/json`
-   **Secret**: The value you set for `GITHUB_WEBHOOK_SECRET`.
-   **Events**: Just the `push` event.
-   **Active**: Must be checked.

You will need to expose your device to the internet and configure port forwarding on your router.
