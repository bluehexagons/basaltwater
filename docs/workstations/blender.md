# Blender on Debian

[Workstations](README.md) · [Editing, export and render workflows](desktop-development.md#blender)

`--blender` installs the newest stable release from
[blender.org](https://download.blender.org/release/) on Debian 12 and 13. It
works on desktops and headless hosts, and needs x86_64. Blender publishes no
Linux ARM build, so setup checks this first and stops on other machines before
it changes anything. Pass `--no-blender` there if a saved setup includes it.

```bash
basaltw setup agent_code_vm 10.0.0.25 agent --blender --lan-access --codex
```

Keep the other options from your usual setup command. Leave 2.5 GB free in
`/opt` for each install or update. A release takes about 1.3 GB, and Basaltwater
keeps the current one and the one before it.

Setup checks the archive against Blender's published SHA-256, confirms that the
new release starts, then makes it the `blender` command. If any step fails, the
release you had stays active. A working installation also survives a rerun while
blender.org is unreachable.

## Upgrade from Debian's package

Rerun setup with `--blender`. It removes the older `blender` package after the
new release starts. Your files, preferences and add-ons in `~/.config/blender`
stay in place.

The first launch of each feature version offers to import your earlier
preferences. Choose the import button, such as **Import Blender 4.3
Preferences**, to keep your settings, or press Escape to decide later. **Save
New Preferences** starts fresh and removes the offer.

[Weekly cleanup](../operations/maintenance-state.md#cleanup-and-state-safety)
later removes libraries that only Debian's package used. The new release does
not need them.

Upgrade every host that shares `.blend` files. Blender 5 saves a format that
4.3 and earlier cannot open. Add-ons written for Blender 4 can need an update.

Setup keeps Debian's package if you also select it with `--apt-install blender`
or another package needs it. `/usr/local/bin/blender` still runs the new release.
Setup also stops at that first check if you installed your own
`/usr/local/bin/blender`. Move that file, then rerun.

## Updates

`auto-update-blender.timer` checks each Sunday at 07:30, plus up to two hours of
randomized delay. It follows new feature versions, which arrive about every four
months, as well as fixes.

```bash
blender --version
sudo systemctl start auto-update-blender.service
sudo journalctl -u auto-update-blender.service -n 50 --no-pager
```

An open Blender keeps running its own version. Restart it to use the new one.

## Go back to the previous release

Pause updates first, or the next check moves forward again.

```bash
ls /opt/blender/releases
sudo systemctl disable --now auto-update-blender.timer
sudo ln -sfn releases/5.3.0 /opt/blender/current
```

Rerun setup, or enable the timer, to follow new releases again.

## Pin a project to one version

Updates remove older releases from `/opt/blender`, so don't point a project
there. Unpack the version you need from
[blender.org](https://download.blender.org/release/) into the project's tool
directory and use that path. A visual recipe can
[check the version](visual-comparison-capture.md#check-a-recipe-tool-version)
before it renders.

## Remove Blender

Pass `--no-blender` in your next setup run, then remove the files.

```bash
sudo systemctl disable --now auto-update-blender.timer
sudo rm -r /opt/blender
sudo rm /usr/local/bin/blender /usr/local/share/applications/blender.desktop
```
