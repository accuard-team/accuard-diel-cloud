# Accuard for Diel Cloud

A skill pack that lets a Diel Cloud run pay on Robinhood Chain without holding the wallet.

The run gets an **agent key**. Your Accuard server holds the wallet, checks each payment against
your policy, and signs only what passes. Anything else waits for you or is blocked, even if the
run was tricked by something it read.

## Install

In your Diel Cloud fork:

```bash
bin/install-skill-pack accuard-team/accuard-diel-cloud
```

## What you need

- An Accuard server the run can reach over **https**. Runs happen on GitHub's machines, so a
  server on your laptop at `127.0.0.1` will not do. Put TLS in front of it.
- Two repository secrets: `ACCUARD_URL` and `ACCUARD_KEY` (from `agent.env`).

- One edit in your fork, or the run will not see them. Diel Cloud only passes on secrets named in
  its own list, so add both names to the `ALL_SECRETS` line in `.github/workflows/diel-cloud.yml`:

  ```
  "ACCUARD_KEY":${{ toJSON(secrets.ACCUARD_KEY) }},"ACCUARD_URL":${{ toJSON(secrets.ACCUARD_URL) }},
  ```

  Put it right after the opening `{`. Without it the skill reports `ACCUARD_UNAVAILABLE`.

Never add `owner.env` or `wallet.env` to the repository's secrets.

## The skill

`accuard-pay` makes one payment: `0.001 ETH to 0x… for the hosting bill`. With no task it reports
the wallet and what is waiting. It is installed disabled, and runs only when you start it.

When a payment needs you, it sends a notification with a decision number and waits 8 minutes.
Answer with `accuard approve <number>` on your machine.

## Limits

- It covers payments made through this skill. Skills that pay another way, such as through a
  custodial wallet's own API, do not pass through Accuard.
- Robinhood Chain only. Pre-release and not audited: keep the balance small.

`skills/accuard-pay/accuard/` is a copy of the [`accuard`](https://pypi.org/project/accuard/)
Python client, so a run has nothing to install.
