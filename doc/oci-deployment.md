# Moving the agent to Oracle Cloud (OCI)

> Open decision 1 of [doc 04](04-status-and-go-live.md) (VPS provider and region) and the procedure to move the running stack there. The quotas and prices below were checked on 2026-11-26.
>
> **Done on 2026-11-30.** The Demo agent and the whole stack run on an Always Free A1 VM in São Paulo (`sa-saopaulo-1`), with a reserved IP. The cutover took the agent down from 14:16:03 to 14:16:57 UTC. The notes "in 2026-11" below come from that move.

## 1. Why OCI

- **Load measured on 2026-11-26** (Windows host, Rancher Desktop):
  - Memory: the 14 containers use about 3.8 GB. SigNoz takes 2.2 GB of that (ClickHouse alone, 1.7 GB), the agent 270 MB and its PostgreSQL 140 MB.
  - CPU: close to idle. ClickHouse uses about 9% and the agent about 0% between cycles.
  - Disk: the volumes hold about 5 GB (Jaeger 2.9 GB, ClickHouse 1.3 GB). The agent's database is 89 MB.
- **What the free allowance covers:** OCI's Always Free Ampere A1 allowance (1,500 OCPU-hours and 9,000 GB-hours a month) keeps one VM with 2 OCPUs and 12 GB running all month, with 200 GB of block storage. That runs the whole compose stack, unchanged, with three times the memory it uses today.
- **ARM (`aarch64`), checked on 2026-11-26:**
  - Images: every image in `deploy/stack.yml` and in the SigNoz manifests publishes `linux/arm64`, and so do the build's `python:3.15.2-slim`, `uv` and Dockerfile frontend.
  - Python packages: every compiled package in `uv.lock` has an `aarch64` wheel, except `pyyaml`, which builds from source on both architectures, as it already does on x86.
- **Discarded:**
  - Google Cloud's free `e2-micro` exists only in US regions, so Binance answers HTTP 451 (doc 01, §2.5), and it has 1 GB.
  - AWS gives new accounts credits for 6 months, not a free tier.
  - Serverless (Lambda with Aurora) does not fit: the agent's WebSocket and Telegram polling need a long-running process, and the fixed IP needs a NAT gateway (about US$ 33/month) besides the database. It would cost more than a VM after a rewrite.
- **Paid fallback, same architecture:** Hetzner CAX21 (4 ARM vCPUs, 8 GB, about €11/month with IPv4 since the June 2026 price increase).
- **Region: Brazil, not Tokyo or Seoul.** Binance's matching engine runs in AWS Tokyo, and an OCI VM in Tokyo or Osaka would cut each request from about 300 ms to a few. That does not pay off here:
  - **Latency:** measured from Brazil on 2026-11-26. A request to `api.binance.com` takes about 290 ms: the connection ends at a nearby CloudFront edge (35 ms), but the request still travels to Tokyo. `demo-api.binance.com` sits in AWS Tokyo itself, at about 300 ms per round trip.
  - **Why it does not matter:** the exits run on Binance's server (OPOCO/OCO). The decisions come minutes after a 15m, 1h or 4h close. The `limit_fok` entries allow 18–20 bps of slippage over the ask. On Demo, all 117 entries sent from Brazil since 2026-10-01 filled, and none was rejected.
  - **Cost:** the same in both. OCI charges the same prices in every region, and the Always Free allowance is the same everywhere. Free-tier capacity per region is not published; *Out of host capacity* reports exist for both countries.
  - **Account:** binance.com stopped serving residents of Japan on 2023-11-30 (they moved to Binance Japan), and its terms restrict use by location. A Brazilian account trading from a Japanese IP is the kind of signal that can trigger a compliance review. Whether the API refuses Japanese IPs is unverified. The `lead_consensus` source, undocumented endpoints of www.binance.com, is the part most exposed to geoblocking. A Brazilian IP matches the account's KYC, and the production key will be restricted to it.
  - **Seoul** is worse than both.
    - It saves less: Seoul is about 30–35 ms from Tokyo.
    - Only Seoul could host the free VM, because South Korea North (Chuncheon) has no Always Free A1.
    - Binance is not registered with Korea's FIU. Google Play has blocked its app there since 2026-01-28, and on 2026-10-13 the FIU ordered the websites of 27 other unregistered foreign exchanges blocked. A VM on a Korean network would lose the API overnight if a later round named Binance.
  - Tokyo becomes worth a paid test only if a strategy turns latency-sensitive (sub-second entries) or FOK entries start to be rejected.
  - **The other regions** are scored in [oci-regions.md](oci-regions.md). Brazil comes first and Abu Dhabi is the fallback. The US, Canada and the Netherlands are on Binance's prohibited list, and the EU has been out since Binance's MiCA exit on 2026-07-01.

## 2. Rules for the move

- **One agent at a time.** The instance lock (a PostgreSQL advisory lock) only stops a second agent on the *same* database. An agent on the VM with its own database, running beside the local one, would manage the same Binance account twice: duplicate entries and two agents adjusting the same protections. Both would also poll Telegram, and `getUpdates` answers 409 to the second poller. So the local agent stops before the dump, and the local stack never comes back up with this `.env` afterwards.
- **Positions stay protected:** the OCOs on Binance keep working while no agent runs. The startup reconciliation picks up whatever filled in the meantime (runbook, §2.1).
- **What moves:** the database moves: positions, intents, fills, events and the A/B tape.
- **What does not move:** the telemetry history (Loki, Jaeger, SigNoz) and Grafana's internal state start empty on the VM. The local volumes stay on the Windows machine until you remove them.

## 3. Account and network (OCI console)

1. **Sign up.** The **home region** is chosen at sign-up and cannot be changed later. Always Free resources exist only in the home region. Choose **Brazil East (São Paulo)**, `sa-saopaulo-1`, or **Brazil Southeast (Vinhedo)**, `sa-vinhedo-1`. A Brazilian IP also matches the Binance account's country.
2. **Upgrade the account to Pay As You Go** (*Billing & Cost Management → Upgrade and Manage Payment*).
   - Usage inside the Always Free limits stays free.
   - The upgrade raises the priority for A1 capacity: *Out of host capacity* is common in the Brazilian regions.
   - The page opens only after the new account's provisioning ends (about half an hour after sign-up). Add the card under *Change Payment Method* first: the sign-up card is not reused. Then *Upgrade your account*.
   - "Your upgrade is in progress" can last a day or two, and the confirmation email comes at the end. In 2026-11 it lasted more than an hour and was done within three days. Steps 3 and 4 do not wait for it.
   - Idle reclamation is not a risk for this stack either way. Oracle may reclaim an Always Free instance when, over 7 days, its CPU (95th percentile), its network and, on A1 shapes, its memory all stay below 20%. The stack's memory (about 3.8 of 12 GB, 32%) keeps it above that. User reports also say a Pay As You Go account is exempt, which Oracle's page does not state.
3. **Create a budget** (*Billing & Cost Management → Budgets*) of 1, with an alert at 100% of the actual spend. Any charge means something left the free allowance. The amount is in the account's currency: a Brazilian account is billed in reais, so the budget is R$ 1.
4. **Create the network:** *Networking → Virtual cloud networks → Actions → Start VCN Wizard → Create VCN with Internet Connectivity*. The wizard also creates a NAT gateway and a service gateway, which cost nothing. Keep the public subnet's default security list, which only allows inbound TCP 22. Open nothing else: Grafana, SigNoz and PostgreSQL listen on `127.0.0.1` and are reached through an SSH tunnel (§9).
   - Optionally, narrow the TCP 22 rule (*Default Security List → Security rules → the rule's ⋯ → Edit*) from `0.0.0.0/0` to your IP with `/32`. If your provider changes that IP, SSH stops answering until you edit the rule again.

## 4. The VM

*Compute → Instances → Create instance*:

| Field | Value |
|-------|-------|
| Image | Canonical Ubuntu, the latest LTS (26.04 in 2026-11). With the A1 shape the console picks its `aarch64` build |
| Shape | `VM.Standard.A1.Flex` (*Change shape → Ampere*), 2 OCPUs, 12 GB |
| Networking | the VCN's public subnet, with a public IPv4 |
| SSH keys | *Paste public key* with your public key (`ssh-keygen -t ed25519 -f ~/.ssh/oci_trade_agent` creates one) |
| Boot volume | 100 GB (leaves 100 GB of the free 200 GB) |

- After the Pay As You Go upgrade the form starts on Oracle Linux and a paid AMD shape (`VM.Standard.E5.Flex`): change both.
- *View estimated cost* shows about R$ 22 a month for the boot volume. That estimate ignores the free allowance ("does not reflect any tier unit pricing").
- If the creation fails with *Out of host capacity*, pick another fault domain or retry later. São Paulo has a single availability domain. In 2026-11 it refused the A1 twice before the Pay As You Go upgrade, and the first attempt after it went through.

**Make the IP fixed.** The production API key will be restricted to this address (doc 01, §2.5), so it has to survive recreating the instance. An ephemeral IP is lost when the instance is terminated. Community reports say free accounts are limited to one reserved IP. The budget alert flags it if the IP is billed. To switch:

1. Go to *Instance → Networking → Attached VNICs → the VNIC → IP administration*, then the address's ⋯ menu.
   - Skip that menu's *Reserve IPv4 address*: it reserves the **private** IP.
2. Choose *Edit → No public IP → Update*.
3. Choose *Edit* again, then *Reserved public IP → Create new Reserved IP Address*, with *Oracle* as the source, and *Update*.

The address changes, so use the new one from here on.

## 5. Host setup

```bash
ssh -i ~/.ssh/oci_trade_agent ubuntu@<IP>
sudo apt-get update && sudo apt-get -y upgrade
sudo apt-get install -y ca-certificates curl git
sudo install -m 0755 -d /etc/apt/keyrings
sudo curl -fsSL https://download.docker.com/linux/ubuntu/gpg -o /etc/apt/keyrings/docker.asc
sudo chmod a+r /etc/apt/keyrings/docker.asc
echo "deb [arch=$(dpkg --print-architecture) signed-by=/etc/apt/keyrings/docker.asc] https://download.docker.com/linux/ubuntu $(. /etc/os-release && echo "$VERSION_CODENAME") stable" | sudo tee /etc/apt/sources.list.d/docker.list > /dev/null
sudo apt-get update && sudo apt-get install -y docker-ce docker-ce-cli containerd.io docker-buildx-plugin docker-compose-plugin
sudo usermod -aG docker ubuntu   # log out and back in, then: docker run --rm hello-world
git clone https://github.com/matheusneder/ai-trade-agent.git ~/ai-trade-agent
```

Ubuntu's unattended upgrades come on by default: security updates, no automatic reboot. After a reboot, the containers come back on their own (`restart: unless-stopped`).

- The first upgrade brings a new kernel. When `/var/run/reboot-required` exists, run `sudo reboot` before anything runs on the VM.
- Docker's repository has a release for each Ubuntu LTS. For 26.04 (`resolute`) it was there in 2026-11.
- OCI's Ubuntu image ships iptables rules that only let TCP 22 in, and that is all this setup needs. Docker puts its own `FORWARD` chains ahead of the image's `REJECT`, so the containers talk to each other unchanged.

**Copy the `.env`** from the Windows machine, from the repository root (PowerShell or Git Bash):

```bash
scp -i ~/.ssh/oci_trade_agent .env ubuntu@<IP>:ai-trade-agent/.env
```

On the VM, run `chmod 600 ~/ai-trade-agent/.env`, then edit the file:

- Delete `DEV_JAEGER_UI`, `DEV_GRAFANA_UI_HOST` and `DEV_SIGNOZ_UI_HOST`. They are for development only.
- Delete `TA_DATABASE_URL` and `TA_SIGNOZ_API_KEY`.
  - The first one is for tools run on the host. It points at `localhost` with the local password, and `deploy/stack.yml` gives the agent its own.
  - The second one belongs to the local SigNoz (§6).
- Add `TA_POSTGRES_PASSWORD` with a strong password. PostgreSQL reads it only at the first initialization of its volume, and the VM starts from an empty one. The local default, `trade_agent_dev`, stays on the local machine.
- Use hex passwords (`openssl rand -hex 24`) for `TA_POSTGRES_PASSWORD` and `GRAFANA_DB_PASSWORD`. `deploy/stack.yml` puts the first one into the agent's database URL without encoding, so `@`, `:`, `/`, `?`, `#` or `%` break it. `deploy/postgres/init` puts the second one inside a quoted SQL string, so a `'` breaks the first initialization.
- Optional, but useful now that the agent runs elsewhere: `TA_HEALTHCHECK_URL` (go-live checklist).

These commands do all of that on the VM. The new passwords are generated there and never printed:

```bash
cd ~/ai-trade-agent && chmod 600 .env
sed -i -E '/^(DEV_JAEGER_UI|DEV_GRAFANA_UI_HOST|DEV_SIGNOZ_UI_HOST|TA_SIGNOZ_API_KEY|TA_DATABASE_URL|TA_POSTGRES_PASSWORD|GRAFANA_DB_PASSWORD)=/d' .env
printf '\nTA_POSTGRES_PASSWORD=%s\nGRAFANA_DB_PASSWORD=%s\n' "$(openssl rand -hex 24)" "$(openssl rand -hex 24)" >> .env
```

The Demo key in use is HMAC, so there is nothing else to copy. An Ed25519 key (`TA_BINANCE_KEY_TYPE=ed25519`) also needs its PEM. Copy `secrets/` and hand the folder to the container's user (uid 10001), which reads it through the read-only mount:

```bash
scp -i ~/.ssh/oci_trade_agent -r secrets ubuntu@<IP>:ai-trade-agent/   # on Windows
sudo chown -R 10001:10001 ~/ai-trade-agent/secrets && sudo chmod 700 ~/ai-trade-agent/secrets && sudo chmod 600 ~/ai-trade-agent/secrets/*   # on the VM
```

## 6. Rehearsal (the local agent keeps trading)

Build the agent's image and check Binance from the VM. A ping returns 200 when the region is allowed and 451 when it is restricted. `account` and `lists` are read-only and need no database. They prove that the image runs on ARM and that the key works from the new IP: a key restricted to another IP answers `-2015`.

```bash
cd ~/ai-trade-agent
docker compose -f deploy/docker-compose.yml build agent
for h in api.binance.com demo-api.binance.com; do curl -s -o /dev/null -m 10 -w "$h: %{http_code}\n" https://$h/api/v3/ping; done
docker compose -f deploy/docker-compose.yml run --rm --no-deps agent trade-agent account
docker compose -f deploy/docker-compose.yml run --rm --no-deps agent trade-agent lists
```

Bring up the stack without the agent and without Grafana. Grafana's *Agente sem telemetria* rule would alert on Telegram while the database is still empty.

```bash
docker compose -f deploy/docker-compose.yml up -d --scale agent=0 --scale grafana=0
docker compose -f deploy/docker-compose.yml ps
free -h
```

**SigNoz dashboards on the VM:**

1. Open the tunnel (§9) and go to `http://127.0.0.1:18080`.
2. Create the admin account.
3. Create a service account with the *Editor* role (*Settings → Service Accounts*).
4. From the Windows checkout, apply the dashboards with that key. Environment variables take precedence over the `.env`, so the local `.env` stays as it is. In Git Bash:

   ```bash
   TA_SIGNOZ_URL=http://127.0.0.1:18080 TA_SIGNOZ_API_KEY=<key of the VM's SigNoz> uv run python -m scripts.signoz_dashboards --apply
   ```

   In PowerShell, set the variables first: `$env:TA_SIGNOZ_URL = "http://127.0.0.1:18080"; $env:TA_SIGNOZ_API_KEY = "<key>"`. Then run the same `uv run` command.

**Optional dump and restore drill.** It times the cutover and catches restore errors early. Take the dump and copy it to the VM with §7, steps 3 and 5, without stopping the agent. Then, on the VM:

```bash
docker compose -f deploy/docker-compose.yml cp ~/cutover.dump postgres:/tmp/cutover.dump
docker compose -f deploy/docker-compose.yml exec postgres createdb -U trade_agent trade_agent_rehearsal
docker compose -f deploy/docker-compose.yml exec postgres pg_restore -U trade_agent -d trade_agent_rehearsal --no-owner --exit-on-error --single-transaction /tmp/cutover.dump
docker compose -f deploy/docker-compose.yml exec postgres psql -U trade_agent -d trade_agent_rehearsal -c "select version_num from alembic_version"
docker compose -f deploy/docker-compose.yml exec postgres dropdb -U trade_agent trade_agent_rehearsal
```

Then delete the drill's three copies of the dump, as in §8. In 2026-11, with a 114 MB database:
- **Times:** the dump took 3 s, the copy to the VM 4 s and the restore 9 s. The dump file was 25 MB.
- **Rest of the rehearsal:** the agent's image built on the VM in about a minute, and the first `up` took about 3 minutes, mostly pulling images.

## 7. Cutover

**When:** outside the hour of a 4h close (00, 04, 08, 12, 16 and 20 UTC). Start right after the `decision.cycle` log lines of a 15-minute close. In 2026-11 they came about a minute after the close: around :15:55, :30:55 and :45:55, and around :01:15 on the hour. The steps take 5 to 10 minutes, and the cost is at most one skipped 15m cycle.

On Windows, from the repository root:

1. **Record the state:** send `/status` on Telegram, and list the protections that must still exist on the VM:

   ```bash
   docker compose -f deploy/docker-compose.yml exec agent trade-agent lists
   ```

2. **Stop the agent:** `docker compose -f deploy/docker-compose.yml stop agent`. Its log ends with `agent.stopped`.
3. **Dump the database.** The dump is written inside the container and copied out, so no shell touches the binary stream.
   - **Git Bash:** prefix the first command with `MSYS_NO_PATHCONV=1`. Without it, Git Bash rewrites `/tmp/cutover.dump` into a Windows path before Docker sees it. `postgres:/tmp/...` in the second command is left alone. PowerShell needs nothing.
   - **`var/`:** it is gitignored. This checkout already has it; on a fresh clone, create it first.

   ```bash
   docker compose -f deploy/docker-compose.yml exec postgres pg_dump -U trade_agent -d trade_agent -Fc -f /tmp/cutover.dump
   docker compose -f deploy/docker-compose.yml cp postgres:/tmp/cutover.dump var/cutover.dump
   ```

4. **Stop the local stack:** `docker compose -f deploy/docker-compose.yml down`. This keeps the volumes, so the local database stays as the pre-cutover copy for a rollback. It also stops the local Grafana before its *Agente sem telemetria* rule fires. From here on, do not run `up` locally with this `.env` (§2).
5. **Copy the dump to the VM:** `scp -i ~/.ssh/oci_trade_agent var/cutover.dump ubuntu@<IP>:`

On the VM:

6. **Restore into the empty database.** The first initialization created `grafana_ro` with `GRAFANA_DB_PASSWORD`, and the dump carries its grants. `--single-transaction` makes a failed restore roll back to the empty database, so a retry does not stop at `relation already exists`.

   ```bash
   cd ~/ai-trade-agent
   docker compose -f deploy/docker-compose.yml cp ~/cutover.dump postgres:/tmp/cutover.dump
   docker compose -f deploy/docker-compose.yml exec postgres pg_restore -U trade_agent -d trade_agent --no-owner --exit-on-error --single-transaction /tmp/cutover.dump
   docker compose -f deploy/docker-compose.yml exec postgres psql -U trade_agent -d trade_agent -c "select version_num from alembic_version"
   ```

7. **Start everything,** the agent and Grafana included. If `main` moved since the rehearsal, run `git pull` first and add `--build`.

   ```bash
   docker compose -f deploy/docker-compose.yml up -d
   docker compose -f deploy/docker-compose.yml logs -f agent
   ```

## 8. Checks after the cutover

- **Startup:** the log shows `agent.started`, with the reconciliation and no `reconcile.orphan_list`.
- **Positions:** `/status` answers with the same positions as before. Only the VM's agent polls Telegram now. `docker compose -f deploy/docker-compose.yml exec agent trade-agent lists` shows the same protections as step 1.
- **Telemetry:** the runbook's table of checks (§1) passes. Telemetry is below 360 s, and logs and traces arrive in Grafana and SigNoz. Run the port loop there on the VM.
- **Decisions:** the next close produces `decision.cycle` lines.
- **Cost:** after 24 h, the budget still shows 0 spent (in the account's currency, §3).
- **Dumps:** once the checks pass, delete the three unencrypted copies of the dump. They are `var/cutover.dump` on Windows, `~/cutover.dump` on the VM and `/tmp/cutover.dump` in the VM's `postgres` container (`docker compose -f deploy/docker-compose.yml exec postgres rm /tmp/cutover.dump`). The rollback does not need them: it starts from the local volume or from a new dump.

With positions open during the move, the cutover also covers the checklist's "at least one restart with open positions". The 2026-11-30 cutover had none open, so it does not cover that item.

## 9. Operating on the VM

- **Access:** SSH tunnel from Windows, on local ports that do not clash with a local stack:

  ```bash
  ssh -i ~/.ssh/oci_trade_agent -N -L 13000:127.0.0.1:3000 -L 18080:127.0.0.1:8080 ubuntu@<IP>
  ```

  Grafana is then at `http://127.0.0.1:13000` and SigNoz at `http://127.0.0.1:18080`. From the phone or any other browser, use the Cloudflare tunnel (§10), which opens no port either.
- **Updates:** the runbook's procedures (§1 and §4) run unchanged on the VM, with `git pull` in `~/ai-trade-agent`.
- **Configuration:** changes to `config/` go through a PR and a pull, never an edit on the VM, because the agent mounts that checkout's `config/`.
- **What stays on the development machine:** the lab, the tests and the dashboard generators. The VM only runs the stack.
- **Rollback:** stop the VM's agent first (`docker compose -f deploy/docker-compose.yml stop agent` on the VM).
  - If it has not opened or closed a position yet, `docker compose -f deploy/docker-compose.yml up -d` on Windows resumes from the pre-cutover database, and the reconciliation catches up with Binance.
  - Otherwise, reverse §7: dump on the VM and restore locally into a new, empty volume.
- **Backup:** the database is backed up daily, encrypted, to Object Storage. The runbook (§4) covers the checks and the restore. The one-time setup, done on 2026-11-30, stays inside the Always Free allowance: a Pay As You Go account gets 10 GB of Standard storage and 50,000 requests a month, and the backups use about 1 GB and 60 requests.
  1. **In the console** (home region, root compartment):
     - **Bucket** `trade-agent-backups`: Standard tier, Oracle-managed keys, private, no versioning.
     - **Dynamic group** `trade-agent-vm` (*Identity & Security → Domains → Default → Dynamic groups*), with the single rule `instance.id = '<the instance's OCID>'`. The OCID is on the instance's page, or comes from `curl -s -H "Authorization: Bearer Oracle" http://169.254.169.254/opc/v2/instance/id` on the VM.
     - **Policy** `trade-agent-backup` (*Identity & Security → Policies*, manual editor). The VM can create and read objects in the bucket, but cannot overwrite or delete them. On 2026-11-30 an overwrite and a delete from the VM both got 404. The third statement lets Object Storage apply the lifecycle rule, so create the policy before the rule. Afterwards, check that the policy's *Statements* tab lists all three: on 2026-11-30 the editor saved only the first two, and the third went in through *Edit Policy Statements*.

       ```
       Allow dynamic-group trade-agent-vm to read objects in tenancy where target.bucket.name = 'trade-agent-backups'
       Allow dynamic-group trade-agent-vm to manage objects in tenancy where all {target.bucket.name = 'trade-agent-backups', request.permission = 'OBJECT_CREATE'}
       Allow service objectstorage-sa-saopaulo-1 to manage object-family in tenancy
       ```

     - **Lifecycle rule** (on the bucket's *Policies* tab, *Lifecycle policy rules → Create rule*): `delete-after-30-days`, target *Objects*, action *Delete*, 30 days.
  2. **On the VM:** install the OCI CLI and create the key file. Copy the key to the password manager (`cat ~/.config/trade-agent-backup.env`). Then install the timer:

     ```bash
     sudo apt-get install -y pipx python3-cryptography && pipx install oci-cli
     (umask 077; mkdir -p ~/.config && python3 -c 'from cryptography.fernet import Fernet; print("TA_BACKUP_KEY=" + Fernet.generate_key().decode())' > ~/.config/trade-agent-backup.env)
     sudo cp ~/ai-trade-agent/deploy/backup/trade-agent-backup.{service,timer} /etc/systemd/system/
     sudo systemctl daemon-reload && sudo systemctl enable --now trade-agent-backup.timer
     ```

     A change to the unit files reaches the VM only after you copy them again and run `daemon-reload`. A change to `backup.sh` arrives with `git pull`.
  3. **Test it:** run one backup and the restore drill (runbook, §4).
- **Still open in the go-live checklist (doc 04, §2):**
  - The production key restricted to the reserved IP.
  - The heartbeat tested with the machine off.

## 10. Grafana and SigNoz over HTTPS (Cloudflare Tunnel)

Both UIs open from any browser, with no port opened on the VM or in the security list. The `cloudflared` service of `deploy/stack.yml` keeps an outbound tunnel to Cloudflare. Cloudflare serves the HTTPS with its own certificate, which it renews, and relays each request through the tunnel to `grafana:3000` or `signoz-signoz-0:8080`. Cloudflare Access sits in front: a browser reaches either login page only after a one-time PIN, emailed to an allowed address. The logins of Grafana and SigNoz still apply after it. The SSH tunnel (§9) keeps working alongside.

- **Why this way:** on 2026-11-30 it was compared with two others.
  - Tailscale Funnel needs no domain, but leaves the login pages open to the whole internet and puts SigNoz on port 8443.
  - Caddy with Let's Encrypt opens ports 80 and 443 and needs its own layer in front of the logins.
- **The trade-offs:**
  - Cloudflare ends the TLS, so it sees the traffic of both UIs.
  - The routes live in the Cloudflare dashboard, and `cloudflared` sits on both compose networks. Whoever controls the Cloudflare account could route a hostname to a service with no login of its own, such as Loki, ClickHouse or PostgreSQL. Turn on two-factor sign-in for that account, and keep non-default passwords on Grafana and SigNoz.
- **Needs:** a domain whose DNS is on Cloudflare, since a tunnel's public hostnames only exist in a Cloudflare zone, and a Cloudflare Zero Trust organization on the Free plan (up to 50 users).

**In the Cloudflare dashboard:**

1. **The domain:** add it (Free plan) and point its nameservers, at the registrar, to the two Cloudflare shows. Go on when the zone is *Active*. A domain registered at Cloudflare is already there.
2. **Zero Trust:** open it, choose the team name and the Free plan.
3. **The tunnel:** *Networks → Tunnels → Create a tunnel → Cloudflared*, named `trade-agent`. Copy the token from the install command it shows (the string after `--token`) and skip the install: the compose service runs the connector.
4. **The Access application,** before the hostnames, so they never answer without it: *Access → Applications → Add an application → Self-hosted*, named `trade-agent`.
   - Destinations: `grafana.<domain>` and `signoz.<domain>`.
   - Policy: action *Allow*, include *Emails* with the allowed addresses.
   - Login method: *One-time PIN*. Session duration: 24 hours.
5. **The public hostnames,** on the tunnel's page. Cloudflare creates the DNS records.

   | Hostname | Service |
   |----------|---------|
   | `grafana.<domain>` | `HTTP`, `grafana:3000` |
   | `signoz.<domain>` | `HTTP`, `signoz-signoz-0:8080` |

   On each hostname, also turn on *Protect with Access* (in its *Access* settings), with the team name and the application's AUD tag. The connector then refuses any request without a valid Access token, so a deleted or misconfigured Access application does not leave the logins open.

**On the VM:**

6. Add to `~/ai-trade-agent/.env`:

   ```bash
   CLOUDFLARE_TUNNEL=1
   CLOUDFLARE_TUNNEL_TOKEN=<the tunnel's token>
   GRAFANA_ROOT_URL=https://grafana.<domain>/
   ```

7. Start the tunnel, and recreate Grafana with its public address, which then goes into the links of its Telegram alerts. `--no-deps` leaves the agent running: it receives the whole `.env` too, and takes the new variables, which it does not use, at its next deploy.

   ```bash
   cd ~/ai-trade-agent && git pull
   docker compose -f deploy/docker-compose.yml up -d --no-deps cloudflared grafana
   docker compose -f deploy/docker-compose.yml logs cloudflared | grep -i "registered tunnel connection"
   ```

**Checks:**

- In a private window, `https://grafana.<domain>` and `https://signoz.<domain>` first show Cloudflare Access's email page, not the UI's login. An address outside the policy gets no PIN.
- After the PIN, each UI asks for its own login.
- The VM's security list and iptables still allow only TCP 22.

**Turn it off:** set `CLOUDFLARE_TUNNEL=0` and delete `GRAFANA_ROOT_URL`, so the alert links stop pointing to an address that no longer answers. Then run `docker compose -f deploy/docker-compose.yml up -d --no-deps cloudflared grafana`, which removes the tunnel's container and recreates Grafana. To retire it for good, also delete the tunnel and the Access application in the dashboard. If the token leaks, delete the tunnel and create a new one: the token is the tunnel's only credential.
