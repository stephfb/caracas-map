# Caracas map

Collects Caracas property listings from Rent-A-House and Century 21 every night, records
price changes and removals, and shows them on a private map over Tailscale.

## Install on the server

```
git clone <this repo> caracas-map && cd caracas-map
sudo ./install.sh ~/caracas.db     # leave out ~/caracas.db to start with no data
```

The installer tests both sites first, then prints the address of the map. It can be run again safely.

## Everyday commands

| Task | Command |
|---|---|
| Watch progress | `journalctl -u caracas-feed -f` |
| Run now | `sudo systemctl start --no-block caracas-feed` |
| Stop the current run (it resumes next time) | `sudo systemctl stop caracas-feed` |
| Next scheduled run | `systemctl list-timers caracas-feed` |
| Get new code | `git pull` (used from the next run) |

## Where things are

- `/var/lib/caracas-feed/caracas.db`: the database. **This is the data; do not delete it.**
- `/var/lib/caracas-feed/backup/`: one copy per weekday
- `/var/lib/caracas-feed/caracas_listings.csv`: the same table for Excel
- `/srv/caracas-map/index.html`: the map page, the only thing shared over Tailscale

The data never goes into this repository; `.gitignore` keeps it out.

## Remove

```
sudo systemctl disable --now caracas-feed.timer
sudo systemctl stop caracas-feed
sudo rm /etc/systemd/system/caracas-feed.{service,timer}
sudo tailscale serve --https=8443 off     # use the port from the map address
```

The data stays in `/var/lib/caracas-feed` until you delete it.

## Rules it follows

It obeys each site's robots.txt and crawl delay, identifies itself, and stops using a site that
refuses it. Data is for personal use, not for republishing.
