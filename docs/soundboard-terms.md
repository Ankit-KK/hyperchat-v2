# Custom Soundboard terms (D3)

Owner decisions, 2026-10-13: **keep the Custom Soundboard terms gate.** Implemented as checklist DASH-11
(`backend/app/soundboard/terms.py`; API in [`soundboard-api.md`](soundboard-api.md)). The text was revised and approved
by the owner on 2026-12-20 (round 12).

- **Current version: `soundboard-2026-12-20`** (owned by the server; the accept request must name it exactly).
- **Rule:** a creator may use the Custom Soundboard only when (1) it is eligible (an admin granted it), (2) its
  **owner** accepted `soundboard-2026-12-20`, and (3) that acceptance is not revoked. Eligibility and acceptance are
  separate controls: granting eligibility never accepts, revoking it never deletes acceptances, and **acceptance alone
  does not grant eligibility**.
- **Who accepts:** the creator owner only. Linked/moderator accounts cannot, and an admin cannot on the owner's behalf.
- **Owner-specific (D13, migration 0019, 2026-10-15):** only the **current** owner's acceptance counts; each owner accepts once per version (`UNIQUE (streamer_id, terms_version, user_id)`). After an ownership transfer the previous owner's acceptance stays as history (not revoked), eligibility is unchanged, and the Custom Soundboard is unusable until the new owner accepts the current version. If the creator later returns to an owner who accepted that version, their acceptance applies again. An unclaimed creator has no owner, so it is never usable.
- **Older acceptances do not count**, `soundboard-2026-10-13` included (nor the legacy `soundboard-2026-07-14` and the table default
  `soundboard-2026-07-13`). Those rows are kept as history, and every currently enabled creator must accept
  `soundboard-2026-12-20` before the Custom Soundboard works again.

---

HyperChat Custom Soundboard – Terms & Conditions

1. Invitation-Only Access — The Custom Soundboard is an exclusive, invitation-only premium feature. Access to the
   feature is not included in any subscription plan and cannot be purchased separately by creators. Eligible creators
   may offer their approved custom sounds for paid playback by viewers through HyperChat, subject to the applicable
   platform rules. Access requires acceptance of these Terms and Conditions.
2. Monthly Content Requirement — The creator must publish at least one reel per calendar month featuring HyperChat.
3. Tag Requirement — Every qualifying reel must tag HyperChat's official Instagram account: `@hype.rchat`.
4. Content Authenticity — The reel must genuinely showcase or promote HyperChat. Low-effort, misleading, spam,
   AI-generated spam, or unrelated content does not count.
5. Content Rights — The creator confirms that they own or have obtained the necessary permissions and licences for all
   audio, video, images, music and other content used in promotional reels or uploaded to the Custom Soundboard,
   including its commercial use and paid playback where applicable.
6. Compliance — The creator must comply with HyperChat's Terms of Service, Community Guidelines, and applicable
   platform policies.
7. Revocation — HyperChat may revoke access if the creator fails the monthly requirement, removes the required tag,
   violates the terms, or misuses the feature.
8. No Guaranteed Availability — HyperChat may modify, suspend, discontinue, or change eligibility requirements at its
   discretion.
9. Acceptance — The creator acknowledges they have read, understood, and accepted the terms. Acceptance alone
   does not grant eligibility: access also requires the creator to have been approved by HyperChat. Access may
   later be revoked.

---

## History: version `soundboard-2026-10-13` (superseded by `soundboard-2026-12-20`; acceptances of it no longer count)

HyperChat Custom Soundboard – Terms & Conditions

1. Invitation-Only Access — The Custom Soundboard is an exclusive premium feature. It is not included with any
   subscription plan and is not currently separately purchasable. Access is provided only after acceptance of these
   terms.
2. Monthly Content Requirement — The streamer must publish at least one reel per calendar month featuring HyperChat.
3. Tag Requirement — Every qualifying reel must tag HyperChat's official Instagram account: `@hype.rchat`.
4. Content Authenticity — The reel must genuinely showcase or promote HyperChat. Low-effort, misleading, spam,
   AI-generated spam, or unrelated content does not count.
5. Content Rights — The streamer confirms they own or have the necessary rights to all audio, video, images, music,
   and other content used in the reel and uploaded to the Custom Soundboard.
6. Compliance — The streamer must comply with HyperChat's Terms of Service, Community Guidelines, and applicable
   platform policies.
7. Revocation — HyperChat may revoke access if the streamer fails the monthly requirement, removes the required tag,
   violates the terms, or misuses the feature.
8. Administrative Penalty — Failure to comply after receiving access may result in an administrative penalty starting
   at ₹250. The final amount may increase depending on severity or repeated violations. Payment does not guarantee
   access restoration.
9. No Guaranteed Availability — HyperChat may modify, suspend, discontinue, or change eligibility requirements at its
   discretion.
10. Acceptance — The streamer acknowledges they have read, understood, and accepted the terms. Access is granted after
    acceptance and may later be revoked.
