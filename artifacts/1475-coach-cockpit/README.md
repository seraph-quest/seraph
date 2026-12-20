# #1475 Coach cockpit screenshots

Per-screen evidence for #1475's acceptance item ("Every Keel screen the
operator uses has a cockpit equivalent, listed in the PR with screenshots"),
captured on 2026-12-16 from the repo's offline cockpit preview
(`frontend/preview/`, #1172) with synthetic Coach fixtures.

No backend, no Cordis runtime and no model was called for any capture. The
preview never proxies to a backend: GET /api/* is answered from
`frontend/preview/fixtures/*.json`, every other method is refused, and a
preview guard blocks cross-origin requests. The Coach fixtures added with this
PR are synthetic preview data (labelled as such in the preview's provenance
header); the `capability_runtime` coach seam in `runtime_status.json` was hand
added the same way the `observer_state` field already was. No composition
bundle is selected by the preview and no capability is activated, so #1204's
operator-patch boundary is not touched: enabling Coach in the managed app
would need the operator's `composition.patch.json` opt-in, which agents never
write, plus a Cordis runtime build.

## Screens

| File | Coach screen | Keel equivalent |
| --- | --- | --- |
| `coach-home.png` | Coach → Home: one message box plus Pain, and "Ready to review" (cooled pain, decision review due, draft waiting for an OK, each hideable until tomorrow) | Home: greeting, one box, agenda (`/`, `HomeChat`, `agenda.ts`) |
| `coach-journal.png` | Coach → Journal: search box, one tab per kind (All, Pains, Issues, Principles, Decisions, Self-images, Wins, Drafts), record list | Journal, tab per kind + Drafts + search (`/journal`, `Journal`) |
| `coach-conversations.png` | Coach → Conversations: thread list, open thread transcript, the record card where it was made ("Journal record" / Open record), the same box in the thread | Conversation (`/c/[id]`, `Chat`, `RecordCard` drafts), sidebar thread list (`Shell`) |
| `coach-where-you-are.png` | Coach → Where you are: seven-day grid against the rhythm with a "Next:" line, plus the Exercises list from both books | "Where you are" grid (`Overview`), Exercises list + "I did it" (`/exercises`, `Exercises`) |
| `coach-trash.png` | Coach → Trash: Restore and Delete forever per item, Empty Trash; shown while it holds something | Trash tab, Delete forever, Empty Trash (`Journal` trash) |
| `coach-draft-editor.png` | Coach → Journal → Drafts: the open record with Keep, Edit, Start a conversation, Conversations about record and Discard | Record editor, principle outcome, start/continue a conversation (`RecordEditor`); drafts with Keep/Edit/Discard |
| `cockpit-coach-off.png` | The cockpit with the coach off: no Coach entry in the section nav | (coach-off boundary, #1475 acceptance) |

Keyboard use is covered by the colocated tests, not these captures:
Enter/Shift+Enter, ⌘Enter keep-draft, ⌘Z undo, `/` and the Esc order live in
`frontend/src/components/coach/CoachPane.test.tsx` and
`frontend/src/components/coach/CoachComposer.tsx`; ⌘K stays the cockpit's own
palette with Coach records in it
(`frontend/src/components/cockpit/CockpitView.coach.test.tsx`).

## Fixture limitations, stated plainly

- The journal fixture serves one record list plus a separate drafts file, so
  the kind filter tabs are not simulated (All and Drafts are correct).
- Journal search and every mutation are POST and the preview refuses them;
  the captures show read states only.
- The conversation-status fixture represents an available own-server route
  (`privacy: "own_server"`); the NEAR refusal state is covered by tests.
- `cockpit-coach-off.png` was captured with the coach seam removed from the
  runtime fixture for that one capture and the fixture restored afterwards;
  the committed fixture keeps the seam so the preview demos Coach on.

## Reproduce

```sh
cd frontend
npx vite --config preview/vite.preview.config.mjs --port <free port> --strictPort --host 127.0.0.1
# open the URL, click Coach, walk the five tabs; the Drafts editor opens from
# Journal → Drafts → the draft record.
```