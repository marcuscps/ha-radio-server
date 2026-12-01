# Contributing

Thanks for considering a contribution.

## Before opening an issue
- Describe the observed behaviour and expected behaviour.
- Include relevant software versions and sanitised logs.
- Remove private network addresses, MAC addresses, USB serial identifiers, hostnames, credentials, tokens, keys and personal information.

## Changes
- Keep changes focused and document configuration or operational implications.
- Do not include local `config/DEFS.json` or anything under `config/generated/`.
- Use `config/DEFS.example.json` for examples. Use documentation-only addresses and placeholder device paths.
- Test configuration-generator changes with temporary definitions and output directories. Do not deploy generated files to a live host as part of a pull request.
- Do not add secrets, private keys, personal access tokens, passwords, or real device identifiers.

## Safety-critical changes
Changes involving radio ownership, nftables rules, fencing, VM control, Keepalived, or HA failover can interrupt radio access or cause split-brain operation.
- Explain failure modes and recovery behaviour.
- Preserve the requirement to positively fence the previous primary before promoting the standby.
- Radio fencing alone is not proof that the old HA VM is stopped.
- Clearly distinguish implemented, tested, and planned behaviour.
- Do not describe untested failover as production-ready.
- Include a safe test plan; do not assume that live failover testing is authorised.

## Pull requests
- Explain the reason for the change and list files affected.
- Describe tests performed and tests not performed.
- Identify any operational risk and rollback procedure.
