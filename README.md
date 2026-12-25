# Airanis Store

The server-side storage of a self-hosted chat app: each user's conversations, projects, settings and files, kept
in sync across their devices, with sharing between the people of a household.

- **Schema-free documents**: clients save JSON documents under a kind and an id; the store never needs to know
  their structure. Logical versions make late or duplicate writes harmless.
- **Attachments**: images and files, stored per user on disk.
- **Sharing**: share a conversation or a whole project with someone; they can write in it, and create new
  conversations in a shared project. `@mentions` notify the person mentioned.
- **Groups**: a family, a flat share… declared once; share a project with the whole group, open a space or a
  mini-app to it.
- **Shared spaces**: documents that belong to the household rather than to one person (a shopping list…).
- **Requests by email**: write to the assistant's address, start the request with a trigger word (`@airanis`, or
  your own), get the answer by mail and in the app. The mailbox stays on your mail server (Stalwart, Postfix/Dovecot,
  a hosted one…); a small connector relays it over IMAP/SMTP. Only verified senders (SPF/DKIM/DMARC) registered by
  a user are heard.
- **Profiles and catalogs**: which tool groups and mini-apps each profile (admin, user, child, or your own) may see, set by
  administrators.
- **Push notifications** with Web Push: browsers, and Android through **UnifiedPush** (self-hosted, no Google
  service needed). Besides messages and mentions, a "notification" document written for someone (by the harness:
  a scheduled task done, an action waiting…) is pushed to them, and a write of a kind in `[push] sync_kinds`
  (default: reminders, deliveries to a device) sends a silent "sync", so the apps act at once. Apps built with
  Firebase (no distributor app on the phone) register an FCM token instead: `[push] fcm_service_account`; Google
  then only carries a type and an identifier, the app fetches the rest from the store.
  The iOS app registers its Apple token: `[push] apns_key` and its three companions, those of the paid developer account
  that signed the app; Apple only carries content sealed for the device.
- **No telemetry.** SQLite to start, PostgreSQL when you want.

Part of [Airanis](https://github.com/Airanis): self-hosted AI you control. It sits behind a gateway that signs users
in; the [harness](https://github.com/Airanis/harness) and [memory](https://github.com/Airanis/memory) complete it.

## Quick start

```sh
pip install -r requirements.txt
cp store.example.toml store.toml               # set [access] admins
AIRANIS_STORE_TOKEN=change-me python -m airanis_store
```

```sh
curl -X PUT localhost:8770/entities/note/n1 -H "Authorization: Bearer change-me" -H "X-Airanis-User: alice" \
     -d '{"text": "buy bread", "updatedAt": 1765400000000}'
curl localhost:8770/entities/note -H "Authorization: Bearer change-me" -H "X-Airanis-User: alice"
```

With Docker: the ready-made image `ghcr.io/airanis/store:0.3` (amd64, arm64), or your own build,
`docker compose -f docker-compose.example.yml up --build`. The container runs without root, as user 10001: the folders mounted for its data must belong to it
(`sudo chown -R 10001:10001 data`), also once when coming from an image that ran as root (0.2 and before).

## Trust model

Only the gateway talks to the store. It proves itself with the bearer token and says who the user is in
`X-Airanis-User` (and their profile in `X-Airanis-Profile`). Never expose the store directly: whoever holds the
token can act as anyone. Header names are configurable, to fit an existing gateway.

## Requests by email

1. Create a mailbox for the assistant on your mail server.
2. In `store.toml`, fill `[email]` (address, trigger, harness) and set `enabled = true`.
3. Run the connector next to the store:
   ```sh
   AIRANIS_EMAIL_TOKEN=… MAIL_USERNAME=assistant@example.org MAIL_PASSWORD=… IMAP_HOST=mail.example.org \
   SMTP_HOST=mail.example.org MAIL_AUTHSERV_ID=mail.example.org python -m airanis_store.mail_connector
   ```
4. Each user registers the addresses they write from (`PUT /email/settings`).

A mail is a request when an unquoted line contains the trigger; the text after it is the request, the rest of the
mail and its attachments (text and images) its context. Mails from unverified senders are quarantined until the
user retries them. Replies are marked `Auto-Submitted`, mails from robots are never answered, and a daily limit
stops runaway loops.

## Texts and languages

What the store sends to the model (the request built from an email, the conversation it leaves in the app) and
the language-dependent parsing (where a quoted reply starts) are in `airanis_store/texts/<lang>.toml`, English
and French shipped. Choose with `[texts] lang` (or `AIRANIS_LANG`); put your own `<lang>.toml` in `[texts] dirs`
to change any key without forking.

## API

| Method | Path | Purpose |
|---|---|---|
| GET | `/entities/{kind}` | The caller's documents of a kind (`metadata_only=1`: ids and versions only). |
| GET / PUT / DELETE | `/entities/{kind}/{id}` | Read, write (body = the JSON document), delete. `X-Airanis-Version` orders writes. |
| GET / PUT / DELETE | `/attachments/{id}` | Files; `X-Airanis-Filename` on upload. |
| | `?space=<name>` | On entity and attachment routes: act on a shared space the caller belongs to. |
| GET | `/spaces` | Shared spaces of the caller. |
| GET | `/users` | Other known users, to share with. |
| GET | `/shares/mine` | What the caller shared. |
| PUT / DELETE | `/shares/{kind}/{id}/{member}` | Share or unshare; `member` may be `group:<name>`. Refused to people who do not take the caller's messages. |
| GET | `/shared` | What others shared with the caller (projects with their conversations); `metadata_only=1`: ids and versions. |
| GET | `/shared/{owner}/{kind}/{id}` | Read a shared item; `known=<version>`: nothing sent when it is still that one. |
| GET | `/shared/{owner}/{kind}/{id}/people` | Everyone in it (owner included): whom one may mention. |
| PUT | `/shared/{owner}/conversation/{id}` | Write in a shared conversation, or create one in a shared project; `base`: see below. |
| GET | `/shared/{owner}/conversation/{id}/attachments/{file}` | A file one of its answers shows, whoever's account holds it. |
| GET / PUT | `/shared/{owner}/conversation/{id}/app[/{page}[/state]]` | The page attached to a shared conversation, and what is done in it: each their own, or in common (its owner chooses). |
| GET / POST | `/mentions`, `/mentions/ack` | Unacknowledged mentions of the caller; acknowledge them. |
| GET / POST | `/push/key`, `/push/subscribe`, `/push/unsubscribe` | Web Push / UnifiedPush subscriptions. |
| GET / PUT | `/mcp-catalog` | Tool groups and who may use them (writing: administrators). |
| GET / PUT | `/miniapps`, `/miniapps/{id}/visibilite` | Mini-apps and their visibility per profile (writing: administrators). |
| GET | `/groups` | Groups of the caller, with their members. |
| GET | `/admin/people` | Everyone, with their profile, devices and groups (administrators). |
| PUT | `/admin/people/{user}/access` | Cut someone off or give their access back; for the gateway, which refuses them (administrators). |
| POST / PUT / DELETE | `/admin/groups[/{name}]`, `/admin/groups/{name}/members/{user}` | Make, rename and delete groups, add and remove people (administrators). |
| GET / PUT | `/email/settings` | The assistant's address, the trigger, and the caller's sender addresses. |
| GET / DELETE | `/email/messages[/{id}]`, POST `…/retry` | Requests received by email and their status. |
| POST | `/email/notify` | Mail a user at their registered address (for the harness). |
| POST / GET | `/email/inbound`, `/email/internal/outbox…` | For the mail connector only (its own token). |
| POST | `/crash-report` | A client's crash report, kept in a local file. |

## Several people in one conversation

Clients send whole conversations. When one is shared, they add `?base=<updatedAt of the copy they started from>` (on
`/entities/conversation/{id}` for its owner, on `/shared/…` for the others): if someone else wrote meanwhile, the store
keeps what both added and answers with the result (`merged`, `data`); `updatedAt` in the answer is the next `base`.
The store signs each new message with its writer (`authorId`, `authorName`): nobody writes in someone else's name. A
member cannot move, rename, pin or archive the owner's conversation.

## Extending

A deployment can add routes and migrations without forking: a module with `setup(app)`, listed in
`AIRANIS_STORE_EXTENSIONS` (and found through `AIRANIS_STORE_EXTENSIONS_PATH`). Inside, `app.state.caller` is the
identity dependency and `app.state.engine` the database. Data migrations use `@migration("2027-01-15-what")` from
`airanis_store.migrations`; each runs once per database.

## Development

```sh
pip install -r requirements.txt pytest httpx
pytest
```

## Changelog

The changes of all the services: [CHANGELOG.md](https://github.com/Airanis/harness/blob/main/CHANGELOG.md) in harness.

## Disclaimer

Airanis is free software made by an individual, provided "as is", without warranty of any kind, as its
[license](LICENSE) states (sections 7 and 8). You run it, and you are responsible for how you use it.

- **An AI can be wrong.** Check important information, above all medical, legal or financial. Never rely on it in an
  emergency.
- **Third-party APIs.** With one, your messages go to that provider, under its terms and at your expense, with your own
  API key. Anonymization reduces what is sent; it is not infallible. The `child` profile is refused when the model is a
  third-party API.
- **Not affiliated.** Names such as Claude, Anthropic, OpenAI, Google or Android belong to their owners and are cited
  only to describe compatibility. Airanis is neither affiliated with nor endorsed by them.

Privacy: <https://airanis.org/legal.html#app-privacy>.

## License

Apache License 2.0, see [LICENSE](LICENSE). You may use Airanis to build your own apps, open or closed; keep the
[NOTICE](NOTICE) file, which credits the original author.

`tools/stand.py` starts this store behind a stand-in for the gateway and the harness, on this machine only: the web and
Android apps' end-to-end tests use it.
