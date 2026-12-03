# Shared Projects and DNS Filtering

## Shared Projects

HomeLab's Syncthing shares a dedicated folder. On HarshyPi the folder is `~/shared-projects`. On Windows it is `.homelab/Shared Projects` inside the HomeLab checkout. Syncthing starts at Pi boot as `homelab-syncthing.service` and at Windows sign-in as `HomeLab Shared Projects Sync`.

Both copies accept only the configured device identities. Windows connects directly to HarshyPi over its Tailscale IPv4 address on TCP port 22000. Global discovery, LAN discovery, relay servers, and NAT traversal are disabled for these instances. The Syncthing management interfaces listen on loopback and use their own credentials.

Changes and deletions within the folder are synchronized. Put copies of folders you want to share into Shared Projects. Read the status page for online and transfer details.

On Linux, `journalctl --user -u homelab-syncthing.service` shows the service log. The Windows log is in `.homelab/syncthing/syncthing.log`. To add another peer, authorize its device ID on the Pi and configure it to connect to the Pi through Tailscale. [Syncthing device setup](https://docs.syncthing.net/intro/getting-started)

## DNS Filtering

On the Pi, `sudo bash ~/projects/homelab/deploy/install-pihole.sh` provisions Pi-hole with the official installer. It checks for existing services and uses the Pi's Tailscale interface for DNS. The administrator interface is password-protected and served over Tailscale HTTPS. The script verifies DNS resolution and publishes the two endpoint addresses to HomeLab. [Pi-hole installation](https://docs.pi-hole.net/main/basic-install/)

Retrieve the generated administrator password from a private terminal with `sudo cat /root/.config/homelab/pihole-admin-password`, or set one with `sudo pihole setpassword`.

To opt in a device, configure it to use the resolver address displayed in HomeLab and test it on that device while connected to Tailscale. For example, `nslookup example.com <resolver-address>` checks resolution over the tailnet. DHCP and global tailnet DNS settings require separate configuration. Pi-hole uses Quad9 as its upstream resolver.
