# Accuard for Diel Cloud

A skill pack that lets a Diel Cloud run pay on Robinhood Chain without holding the wallet.

The run gets an **agent key**. Your Accuard server holds the wallet, checks each payment against
your policy, and signs only what passes. Anything else waits for you or is blocked, even if the
run was tricked by something it read.

## What you need

- An Accuard server the run can reach over **https**. Runs happen on GitHub's machines, so a
  server on your laptop at `127.0.0.1` will not do. Put TLS in front of it.
- Two repository secrets: `ACCUARD_URL` and `ACCUARD_KEY` (from `agent.env`).
- One edit in your fork, or the run will not see them. Diel Cloud only passes on secrets named in
  its own list, so add both names to the `ALL_SECRETS` line in **two** workflows,
  `.github/workflows/diel-cloud.yml` (the run) and `.github/workflows/messages.yml` (its CI test
  `test_all_secrets_allowlist.sh` fails if the two lists differ):

  ```
  "ACCUARD_KEY":${{ toJSON(secrets.ACCUARD_KEY) }},"ACCUARD_URL":${{ toJSON(secrets.ACCUARD_URL) }},
  ```

  Put it right after the opening `{`. Without it the skill reports `ACCUARD_UNAVAILABLE`.

Never add `owner.env` or `wallet.env` to the repository's secrets.

## The skill

`accuard-pay` makes one payment: `0.001 ETH to 0x… for the hosting bill`. With no task it reports
the wallet and what is waiting. It is installed disabled, and runs only when you start it.

When a payment needs you, the run ends and Diel Cloud sends you its notification with a decision
number. Diel Cloud sends notifications only after a run ends, so the run does not wait for you.
An approval is good for 10 minutes and works once:

1. On your machine, within 10 minutes of the hold (the notification comes a minute or two after
   it): `accuard approve <number>`.
2. Within 10 minutes of approving, start `accuard-pay` again with `decision <number>` as its
   variable, from the dashboard or with
   `gh workflow run diel-cloud.yml -f skill=accuard-pay -f var="decision <number>"`.
   That run sends exactly the payment you approved, nothing else.

If you miss a window, nothing is sent. Run the payment again.

## Limits

- It covers payments made through this skill. Skills that pay another way, such as through a
  custodial wallet's own API, do not pass through Accuard.
- With `EGRESS_MODE=enforce`, your server's host must be on the run's egress allowlist (built by
  `.github/scripts/iron-config.mjs`), or every call fails as unreachable.
- Robinhood Chain only. Pre-release and not audited: keep the balance small.

`skills/accuard-pay/accuard/` is a copy of the Python client, [`accuard` on PyPI](https://pypi.org/project/accuard/),
whose source is in the `python/` folder of [accuard-team/accuard](https://github.com/accuard-team/accuard).
