# BriansWireless

Open-source software to run a wireless carrier: customers, SIM cards, phone numbers, prepaid plans, real-time metering, billing, and moving numbers in and out. License: AGPLv3.

It needs Python 3.11 or newer and nothing else. To serve phones it works with [Open5GS](https://open5gs.org) (4G and 5G data) and [Kamailio](https://www.kamailio.org) (calls and texts), both open source.

```bash
python3 -m brianswireless demo     # one customer's first months, on a throwaway database
python3 -m unittest                # the tests
```

## How service works

- **Prepaid.** Each month is paid at its start. A customer can never owe money.
- **No overage charges.** When the data allowance is used up, the line slows down. The Device plan stops instead.
- **911 always goes through** the software's checks: suspended line, blocked phone, no SIM, no money, even a broken database.
- **Unpaid lines** keep working for 3 days, are then suspended, and end after 30 more days.
- **Calls abroad** are charged per started minute from the balance. Money is set aside before each stretch of the call. Destinations without a rate are blocked, as are premium and Caribbean +1 numbers often used for fraud.
- **Account protection.** Customers can lock their account against SIM swaps and transfers. Each request sends a notice. Wrong PINs lock out, and a staff PIN reset holds swaps and transfers for a day.

Plans, taxes, rates and time limits are in [`brianswireless/config.json`](brianswireless/config.json). **The prices are placeholders, not a costed business plan, and all taxes are zero until you set them.** To use your own copy, set `BW_CONFIG` to its path.

## Set it up

```bash
python3 -m brianswireless init
python3 -m brianswireless add-numbers +12025550100 +12025550101
python3 -m brianswireless make-sims 2 sims.csv
python3 -m brianswireless add-account "Ann Lee" ann@example.com CA      # asks for a PIN
python3 -m brianswireless pay 1 3000 receipt-1                          # cents, then a unique reference
python3 -m brianswireless activate 1 <iccid from sims.csv> basic
python3 -m brianswireless status 1
```

Run `daily` at least once a day (renewals, suspensions, number recycling) and `send-notices` every minute (needs `BW_SMTP_HOST`, `BW_SMTP_USER`, `BW_SMTP_PASSWORD`, `BW_MAIL_FROM`). `check` confirms the books balance. `--help` lists every command.

`init` writes a master key next to the database. Back it up separately. Without it the SIM keys and PINs cannot be used. With both files, a thief can clone SIMs.

## Web API

```bash
export BW_STAFF_TOKEN=$(openssl rand -hex 32) BW_NETWORK_TOKEN=$(openssl rand -hex 32)
python3 -m brianswireless serve --port 8080
```

Send `Authorization: Bearer <token>`. It listens on this computer only and has no encryption of its own, so put an HTTPS proxy in front before opening it to a network. All addresses are listed at the top of [`api.py`](brianswireless/api.py). The network ones:

| Address | Purpose |
|---|---|
| `POST /network/auth` | 4G and 5G SIM authentication vector, and resynchronisation |
| `POST /network/sessions` | Start data or a call. The reply says how much may be used, and at what speed |
| `POST /network/reports` | Report use and get the next grant. Resending is harmless |
| `POST /network/texts` | Authorise a text |

Incoming calls and texts are free and are not metered.

## Connecting 4G and 5G data

One command loads your lines into it, meters data as it is used, slows a line down when its allowance runs out, and cuts off stopped lines:

```bash
python3 -m brianswireless serve-gy --mme mme.localdomain --amf 127.0.0.5:7777 --sync "mongosh --quiet"
```

Leave out `--amf` if you have no 5G. Tell Open5GS about it. Add this peer to the `freeDiameter` settings of both the SMF and the MME:

```
ConnectPeer = "ocs.localdomain" { ConnectTo = "127.0.0.1"; No_TLS; };
```

and this to `smf.yaml`, so that data is refused, not given away, when charging is down:

```yaml
smf:
  ctf:
    enabled: yes
```

**5G needs a patched Open5GS.** The standard one never asks for charging on 5G standalone, so data there would be free and unlimited. The patch changes only the SMF. Build Open5GS from source with it:

```bash
git clone https://github.com/open5gs/open5gs && cd open5gs
git checkout 881351f308a9b1f3eb33268a3195cf1bd939d255
git apply /path/to/BriansWireless/open5gs/5g-charging.patch
```

If your names differ from the Open5GS defaults, see `serve-gy --help`. The realm must be the SMF's own.

What happens then:

- **Allowance used up:** within seconds the phone is told to reconnect, and comes back at the slow speed. The radio enforces the speed. A plan with no slow speed (Device) loses data instead, and cannot rejoin until it renews or changes plan.
- **Blocked, suspended, cancelled or swapped SIM:** the phone is disconnected, usually within 10 seconds.
- **Renewed or upgraded:** the phone reconnects at full speed. After a block is lifted, the customer may need to restart the phone.
- **Restarts:** nothing already reported is lost, and changes made while it was down are passed on afterwards.
- Access points in `free_apns` (voice over 4G) are not counted. Those in `emergency_apns` are never refused.

Limits:

- **Do not offer 5G standalone without the patch above.** 4G, and 5G that runs on a 4G core, need no patch.
- Let Open5GS authenticate the SIMs. `/network/auth` is for cores that ask an outside system. Using both for one SIM makes the counters disagree.
- The link has no encryption. Keep it on one machine or a private network.
- `config.json` uses the test network code 001-01. Use your own when you have one.

`export-open5gs` writes the same subscriber update to a file, for doing it by hand. It holds SIM keys: delete it after use.

## Connecting calls and texts

Phones call and text over 4G and 5G through a voice system (IMS). Kamailio 5.7 is that system here, and this writes its settings:

```bash
python3 -m brianswireless make-voice voice --trunk sip.example.com:5060 --emergency 192.0.2.8:5060
cat voice/hosts | sudo tee -a /etc/hosts
```

`--trunk` is the company that carries calls to other networks. `--emergency` is the service that delivers 911 calls. **Without it, 911 calls will not connect here**; the phone is told to try another way.

Then run these, each in its own window or service. The three Kamailio servers and the text server each need an address of their own:

```bash
for s in icscf scscf pcscf; do kamailio -DD -E -m 128 -f voice/$s.cfg & done    # as root, for IPsec
python3 -m brianswireless serve-sms
python3 -m brianswireless serve-gy --host 127.0.0.20 --scscf scscf.localdomain ...   # and the options above
```

If `serve-gy` does not listen on 127.0.0.1, give `make-voice` its address: `--ocs ocs.localdomain=127.0.0.20`. The same address goes in the Open5GS `ConnectPeer` lines.

In Open5GS:

- `hss.yaml`: under `hss:`, set `sms_over_ims: "sip:127.0.0.34:7060"`.
- The HSS's `freeDiameter` settings: add the Kamailio servers as peers.

  ```
  ConnectPeer = "icscf.localdomain" { ConnectTo = "127.0.0.32"; Port = 3869; No_TLS; };
  ConnectPeer = "scscf.localdomain" { ConnectTo = "127.0.0.33"; Port = 3870; No_TLS; };
  ```
- `smf.yaml`: under `smf:`, list the P-CSCF, which phones talk to, as `p-cscf: [ 127.0.0.31 ]`. With real phones it must be an address they can reach.

What happens then:

- **Calls** are charged by the second or minute as the plan says, and are cut off when the allowance or balance runs out. Unanswered calls are free.
- **Blocked lines** cannot start calls. A call already in progress ends at its next check, within `quota_minutes` (5).
- **Texts** are kept for up to 3 days (`text_keep_days`) if the phone is off. The words are erased once delivered.
- **911 calls** are never charged, checked or refused. **A text to 911 gets an automatic answer** saying to call instead.

Limits:

- **Texts to other carriers' customers are refused**, and not charged. They need a text gateway company.
- **Text-to-911 is not connected.** Carriers must support it where a 911 center asks for it.
- **Restarting Kamailio** signs all phones out until they register again, which can take up to an hour.
- One of each server. There is no voicemail or picture messaging.
- Kamailio 5.7 can crash when given some phone number forms. The settings here avoid the two crashes we met. Keep them if you edit.
- Give your phone company's fixed IP address as `--trunk` to receive calls from it. It sends them to the S-CSCF, port 6060. Let no one else reach that port.

## What has and has not been checked

- **Data, against real Open5GS 2.8 and MongoDB 7**, with its simulated tower and phone on one machine: bytes counted exactly on 4G and 5G, slowdown and rejoin, plans that stop, upgrades, blocking a phone in use, free voice traffic, and data refused while charging is down.
- **The 5G patch:** Open5GS's own tests still pass, except two that need IPv6, which our test machine lacks.
- **Calls and texts, against real Kamailio 5.7** with software phones: calls between customers, to and from an outside line, busy, unanswered, paid by the minute until the money ran out (cut off at 60 seconds, balance exactly zero), 911 without a registration or while charging was down, texts to a phone that was off, and forged messages meant to get free calls or text as someone else.
- SIM cryptography matches the 3GPP and FIPS test vectors, and Open5GS's own C code for the 4G and 5G keys.
- Random sequences of payments, calls, plan changes and renewals never unbalance the books or overdraw an account.
- **Not tested: the encrypted link (IPsec) between phones and the voice system.** Most real phones insist on it. It is set up and its first step was checked, but no encrypted message has passed.
- **Not tested:** real SIM cards, phones or radios, sound quality, a busy network, or a real phone company. SQLite suits a small carrier; no load test has been done.

## Before selling service in the US

The software does not make you a licensed carrier. Get a telecom lawyer. At least:

- **A network:** a wholesale deal with a carrier that owns towers (an MVNO), or your own spectrum and radios.
- **FCC registration** (Form 499-A), universal service payments, yearly customer-privacy (CPNI) certification, CALEA wiretap support, and state registrations and taxes.
- **Robocall Mitigation Database filing.** The FCC [reminded MVNOs in February 2026](https://docs.fcc.gov/public/attachments/DA-26-174A1.pdf) that this includes them.
- **SIM-swap and port-out rules** (47 CFR 64.2010(h) and 52.37). [Compliance has been required since December 17, 2026](https://natlawreview.com/article/fcc-sim-swap-and-port-out-fraud-compliance-deadline-set-dec-17). The locks, notices and PIN checks here are meant to help. They have not had a legal review, and staff training and fraud handling are up to you.
- **911 delivery and location.** This software passes 911 calls on. Someone must take them to the right call center with the caller's location.
- **Number aging.** Returned numbers rest 60 days here. [The rule is 45 to 90](https://nanpa.com/sites/default/files/2024-07/NANPA_45_Day_Min%20Aging_Reminder.pdf) for residential numbers.
