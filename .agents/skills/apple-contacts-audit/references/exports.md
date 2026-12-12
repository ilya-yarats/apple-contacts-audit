# Export and audit vCards

## Get a snapshot

1. In Contacts on Mac, select the account or list to audit. Record its label, export date and independent count if available. Export one account at a time when source ownership matters. Avoid entering an All Contacts export alongside exports of its component accounts.
2. In Contacts → Settings → vCard, enable export of notes and photos for an audit that needs them. Record both settings. The options and My Card privacy settings can affect exported fields.
3. Select all cards in the intended scope and use File → Export → Export vCard. Retain the original file. For planned live merges or deletions, also use File → Export → Contacts Archive and keep the archive private. For accounts that do not restore through Contacts, verify the provider's recovery mechanism.
4. Run the script in the same trusted environment as the exports. The tool reads UTF-8 vCard 3.0 and 4.0, including folded content and grouped property labels. For 2.1, quoted-printable or another encoding, export in a supported format and check the count again. Preserve the original while re-exporting. The script does not repair, rewrite or import a snapshot.

[Apple export and archive instructions](https://support.apple.com/en-afri/guide/contacts/adrbdcfd32e6/mac)

## Read the report

| Field | How to use it |
| --- | --- |
| `scopes` | `matched` means the file count agrees with the supplied count. `unverified` means there was no independent count. `mismatch` calls for checking the selection, representation and export. Counts verify the declared snapshot scope only. |
| `identical_exports` | Two labels have byte-identical files. Resolve accidental repeat exports before proposing cross-scope actions. |
| `cards` | IDs such as `icloud:12` and physical `start_line` values refer to that exact file. Confirm its SHA-256 from `scopes` first. The identifier is local to the report. Field counts and flags help locate data without printing raw values. |
| `evidence` | Each row covers one shared signal. Review the records directly for contradictions. Multiple rows can refer to the same cards. |

- **Name** uses case, Unicode composition and whitespace normalization of display or structured names. Different name orders, aliases and transliterations require review. A common first name can produce a group.
- **Email** ignores case in the domain, preserves local-part spelling, dots and plus tags, and uses a conservative address pattern. Shared inboxes and reassigned accounts are possible.
- **International phone** compares explicitly international numbers with their extensions, if expressed as `;ext=`. Local numbers, other extension syntax, and URI parameters such as `phone-context` remain in the source and require review. Number formatting is a comparison aid and does not verify validity.
- **Same payload** compares sorted unfolded property lines with details present, excluding version and bookkeeping fields `UID`, `X-ABUID`, `REV`, and `PRODID`. Grouping information, parameters, labels, photos and custom property lines remain part of this comparison. The match is evidence about the export and does not establish that account metadata or list memberships match.
- **Photos** distinguish missing fields, references, empty values, invalid Base64, unknown formats, and inline bytes with a JPEG, PNG, GIF or WebP header. A header indicates a recognizable format and still needs a decode check. References are never fetched. An export without photos may reflect the export settings.

Default output includes no names, phone numbers, email addresses, notes, photo bytes or source file paths. It still describes a private address book. Use neutral scope labels and keep the report local. Output requires an existing directory and a new filename. The script creates the report with owner-only permissions on macOS and other POSIX systems.

[RFC 2426 (vCard 3.0)](https://www.rfc-editor.org/info/rfc2426/) · [RFC 6350 (vCard 4.0)](https://www.rfc-editor.org/info/rfc6350/)

## Preview a phone format change

Once the user selects a snapshot card ID from the audit, run the same command with these additional arguments:

```sh
--preview-tel icloud:1 --preview-out /private/path/phone-preview.json
```

Choose new paths for the audit and preview. A preview with status `proposed` identifies the export by SHA-256, the scope and card, the selected `TEL` line, and the exact values before and after. A preview may be `unchanged` or `blocked`. Local numbers, ambiguous fields and unsupported formats need manual review. A known count mismatch or byte-identical exports block an affected proposal. A count of unknown completeness remains marked `unverified`. Before relying on a preview, compare its SHA-256 to the source and confirm the exact current card and value.

Treat the preview as contact data. It can contain the phone value and its field header. Keep it outside repositories and shared folders. The ordinary report continues to omit contact values.
