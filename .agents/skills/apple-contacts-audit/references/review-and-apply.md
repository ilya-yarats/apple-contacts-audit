# Review, save and recover one contact

## Local rehearsal

Run `python3 -B scripts/review_server.py --demo --open` from the skill folder. Only the bundled sample is available, with ten invented people and two group records. The server keeps a disposable copy in memory. It refuses imports, iCloud and public network operations. Select the first pair and check the proposed union and the detailed plan. Apply and restore require separate actions. A retry with the same token does not create another record. A changed snapshot or superseded plan blocks the change. Only the first two pairs support rehearsal. Stop the server to discard the session.

The demo's profile, dates, picture and source under `example.test` are fictional. An exact name and profile URL identify the local example. Selecting a fact adds its source and date to the independent export. This exercise cannot establish provider recovery.

## Browser review

Start an empty offline session with `python3 -B scripts/review_server.py --open`. The example link opens an isolated in-memory book with its own selections, plan and undo. Leaving the example returns to the ordinary session. The example cannot import files, search the web or use a connected book.

Drop one or two vCards or choose files. Import settings hold each file's source label and expected count. Use the list to filter suggested matches or choose a pair manually. Expand the extra fields to inspect structured names and custom properties. The final review groups values and includes the full vCard field list in a disclosure. Previewing leaves the saved draft intact. Explicitly saved offline choices are scoped to an ordered pair within one imported snapshot. A new import or server shutdown discards them. Connected review keeps one active selection tied to the current pair and public profile.

Keep the session link private. Use distinct scope labels and up to 32 MiB combined. Supply independent counts when available. Choose the left contact and an optional second contact. The arrows bring a side's field into the middle. Choose both when multiple values are supported. Name includes formatted and structured name. Group labels travel with their fields. Review the result before downloading a new `merged-contact.vcf`.

Use the three lists to review direct matches, unnamed cards and missing fields for a linked Wikidata profile. A likely pair needs matching names plus a phone and email unique to the pair. Groups stay compact. Name-only matches, shared contact channels and conflicts require manual verification. Use the full field view and check the final property list before exporting. Binary fields show a short SHA-256 fingerprint.

The browser keeps an undo cursor per ordered pair and snapshot in the current tab. Use Command+Z or Ctrl+Z to undo a plan edit, and Shift+Command+Z, Ctrl+Shift+Z or Ctrl+Y to redo it. Open the history to inspect changes before moving to a specific step. The start is the plan as opened, including any saved choices or suggested defaults. An actual edit after undo replaces the remaining steps for that pair. A tab reload clears this history. New imports and completed rehearsal changes invalidate it. Undoing a field does not reverse a confirmed merge or write. Use the separately confirmed action for that operation.

Choosing both ordinary notes creates one NOTE with a blank line between comments. Across files, start with the left notes only. A grouped label, address code or source annotation with no primary field on the right blocks the pair. Keep the original and open that card separately. Keep typed or grouped notes for manual review. Duplicate values are collapsed across the two sides only when the parameters and associated labels agree. Repeated category properties preserve the exported values. Separate group cards, identifiers, and data omitted by the exporting application cannot be recovered from a newly exported individual card. Keep both source files.

Start the UI or MCP script with `--connected` only for authorized external work. Without this flag both services reject iCloud and public lookup requests. Wikidata search takes the public name and any public context words you explicitly enter. Choose the person after comparing their description. Each suggestion includes a source and check date. Employer, position and occupation map to `ORG`, `TITLE` and `ROLE`. Check time qualifiers and conflicts with known information. Historical claims shown as unavailable cannot be selected.

For a photo inspect the Commons file page, source identity, author and reuse terms. A Commons file can have attribution or other conditions. The photo workflow uses a bounded JPEG or PNG; the selected file is embedded in the vCard. Chosen facts carry private group metadata in `X-CONTACTS-SOURCE` with the source and check date, and available photo credit and licence information. A downstream contact app may omit such extensions. Keep a local export if you need the original provenance. When searches yield no match or the source is unavailable, existing fields remain available for manual review.

## Local MCP tools

Run `python3 -B /absolute/path/apple-contacts-audit/scripts/contacts_mcp.py` as a stdio MCP server. The process serves the same in-memory review in a loopback browser while the client connection stays open. Its private session link grants access to the current review. Avoid sharing it in logs or messages to other people. Use absolute paths to regular `.vcf` or `.vcard` files. Paths containing symlinks are declined. On macOS choose the resolved path, including `/private` for files under a symlinked temporary directory.

From the project root choose the command matching your installation and open a fresh client session.

```sh
codex mcp add contacts-review -- python3 -B "$PWD/.agents/skills/apple-contacts-audit/scripts/contacts_mcp.py"
```

```sh
claude mcp add --scope local --transport stdio contacts-review -- python3 -B "$PWD/.claude/skills/apple-contacts-audit/scripts/contacts_mcp.py"
```

For an extracted plugin wrapper, point the command to the script under `skills/apple-contacts-audit/scripts/` inside its stable local installation directory. Register the server once per client.

| Tool | Inputs and result |
| --- | --- |
| `contacts_open` | One or two explicit file paths and scope labels, optional expected counts. Returns the snapshot ID and browser link. |
| `contacts_inventory` | Snapshot ID plus optional offset and limit. Names appear only when requested. |
| `contacts_queues` | Snapshot ID. Lists signals, unnamed cards and enrichment candidates without contact values. |
| `contacts_compare` | Snapshot ID and selected left ID, optional right ID. Shows grouped fields and available choices. |
| `contacts_search` / `contacts_person` | Selected card(s), user-authorized public search text, then one identity from those results. Returns dated attributed facts. |
| `contacts_draft` / `contacts_export` | Selected card(s), field choices and optional public fact IDs. For selected facts pass `verified_person_id` only after a second identity check beyond the name. Preview changes and retained fields or save a private vCard at a new designated path. |
| `contacts_cloud_status` | Reports the configured book and availability. |
| `contacts_book_plan` | One file in offline mode. Send `snapshot_id`, ordered `left_id` and `right_id`, and `choices`. Check `omitted`, `retained`, `groups` and the two counts. The remaining record retains A’s identity. |
| `contacts_book_apply` / `contacts_book_undo` | Send the current `snapshot_id`, `id` and `confirmed: true` after separate approval. Apply uses the reviewed plan ID. Undo uses the most recent `undo_id`. Both return a fresh snapshot ID and scoped SHA-256. Re-list matches before the next pair. |
| `contacts_book_export` | Save the current offline book with `snapshot_id` and an unused absolute `path` ending in .vcf. The original stays untouched. Downloaded copies have their own lifecycle. |
| `contacts_cloud_load` | Loads one contact by exact full name from the configured iCloud book. Add an explicit `incoming_path` to include a donor export. |
| `contacts_cloud_prepare` | Prepare one new card or a scoped existing-card update. Returns exact target, fields and plan ID. |
| `contacts_cloud_apply` | Current snapshot, reviewed plan ID and explicit confirmation. Returns a receipt after provider readback. |
| `contacts_cloud_undo` | Current snapshot, receipt ID and explicit confirmation. Performs conditional recovery and readback. |

Contact values returned through MCP enter the host client's context. Omit private fields from conversation summaries unless needed.

## iCloud setup and scope

Open your private loopback session link and use its iCloud connection form. Enter the Apple Account and app-specific password yourself. Only discovered book labels and temporary selection IDs are returned to the form. Select one book within five minutes. Credentials are held by this local process for its connection to Apple. Closing the browser tab leaves the local server running; stop that process to end its session. The same form is available through the private link returned by MCP.

For a terminal-based setup run `python3 -B scripts/icloud_contacts.py review`. Enter your Apple Account and app-specific password at the hidden password prompt. Discovery reads book names and URLs. Choose the intended book explicitly. Alternatively provide `CONTACTS_ICLOUD_USER`, `CONTACTS_ICLOUD_APP_PASSWORD` and `CONTACTS_ICLOUD_BOOK_URL` in the UI or MCP server's process environment. Configure secret injection privately for your client. Use `python3 scripts/icloud_contacts.py books` with the first two variables to list books. Check settings with `python3 scripts/icloud_contacts.py status`. Configured status reflects local settings; online access is checked during the operation. [Apple account instructions](https://support.apple.com/en-us/102654).

Live writes accept a single individual vCard 3.0 up to 4 MiB. To update an existing contact, load it from the selected iCloud book by its exact full name. A unique result in the selected book becomes the left card and pins the provider resource for the review. This also works when a macOS export omits UID. If using a left export that contains UID, the adapter resolves its exact resource and reads it again. File updates also require the same nonempty display name. If both sides have phone numbers, at least one must match. The same rule applies independently to email. These checks can detect conflicts but cannot prove book membership. Prefer opening the exact resource directly. The target UID, existing values of the reviewed fields and strong ETag must agree. Other fields come from the freshly read server record.

Create adds one UUID-addressed independent card under an absence precondition. Either operation compares the provider readback with the intended values. A concurrent edit, unsupported group, provider transformation or uncertain readback can stop the operation. A retry uses the same plan ID. The adapter accepts reordered lines, changed folding and server revision stamps. Other changes to the readback require review.

## Receipts and recovery

Keep the exact plan ID shown before saving; it also identifies the receipt. The local journal stores the reviewed content and original vCard for updates before writing. The default path is `~/.local/state/apple-contacts-audit/icloud`. The directory is owner-only. Use `CONTACTS_ICLOUD_JOURNAL_DIR` to select a private location. Anyone with access to your local user files or backups may be able to read these contact values.

After interruption or restart, launch these commands from the installed skill directory with the same account, collection and journal environment.

```sh
python3 scripts/icloud_contacts.py receipts
python3 scripts/icloud_contacts.py inspect RECEIPT_ID
python3 scripts/icloud_contacts.py backup RECEIPT_ID --out /private/path/before.vcf
```

`receipts` lists up to 50 recent operations. `backup` exports the pre-update card to a new private local file. A new-card receipt records that the target had been absent. Only with the original write still approved, run `python3 scripts/icloud_contacts.py commit RECEIPT_ID` to reconcile the same operation. It reads the resource first and applies the original precondition when a retry is appropriate. Repeating a verified plan reads the existing result. An uncertain or changed resource should be inspected before further action.

For an approved reversal use the UI's undo or `python3 scripts/icloud_contacts.py rollback RECEIPT_ID`. Undo restores the original card for an update or removes the newly created card for a create. The current ETag must still match the version saved by that operation. The adapter checks the resulting state. If another editor changed this record, inspect the current card and the backup before making a new decision. [CardDAV specification](https://www.rfc-editor.org/rfc/rfc6352.html).

## Verify on an iPhone

For a live trial use one clearly named fictional card and a known book. Record the receipt and provider readback for the exact name and fields. Open Contacts on the intended iPhone, select the matching iCloud list, search the unique test name, then inspect the actual address, job or photo reviewed. Record which fields and device were observed. macOS import, browser draft, CardDAV readback and the iPhone detail screen are separate observations. If using Apple's Contacts import as another route, review its account and duplicate dialog. [Apple's import guide](https://support.apple.com/guide/contacts/resolve-duplicates-while-importing-contacts-adrbk1498/mac).
