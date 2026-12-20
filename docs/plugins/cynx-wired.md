# CyNX Wired

A separate Raspberry Pi service for USB Switch control, not a Cynthia plugin.
The bot-side [CyNX plugin](cynx.md) discovers and owns its session.

## Install on the Pi

Use a USB device-mode Pi, 64-bit Linux/systemd, and Python 3.13+.
The tested Pi 4B needs adequate power and a data-capable device-port cable;
the dock alone may not power it reliably.
Enable `dtoverlay=dwc2,dr_mode=peripheral` under `[all]` in
`/boot/firmware/config.txt`, then reboot.

```bash
git clone https://github.com/serenagrace/cynx-wired.git
cd cynx-wired
python3 -m venv env
env/bin/python -m pip install -e .
cp config.example.yaml config.yaml
cp .env.example .env
chmod 600 .env
sudo bin/install_service.sh
sudo systemctl enable --now cynx
```

Run the installer from the non-root service account. It installs reviewed
root-owned USB hooks and narrow sudo permissions; it does not start the service.

## Configure the bot

Match command/macro ports and `CYNX_PASSPHRASE`.
Default channels are TCP 3140/3141 and UDP 3140 discovery.
Restrict them to a trusted LAN; the passphrase is not transport encryption.
USB stays idle until an authenticated client connects.

## Limits and recovery

The first authenticated host owns the session. Network-loss grace, cleanup,
and detach are bounded. Completion confirms timed reports, not game effects;
partial actions or process restarts can repeat input.
Keep the Switch awake. Analog sticks, motion, SL/SR, and wake-from-sleep are unsupported.

Check `/cynx status`, Pi journal, `/sys/class/udc`, cabling, power, and controller
assignment before unattended use.

[Source and full hardware guide](https://github.com/serenagrace/cynx-wired) · [Bot-side contract](../cynx.md) · [Catalog](README.md)
