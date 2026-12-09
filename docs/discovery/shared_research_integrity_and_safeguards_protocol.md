# Project ORBIT — Shared Research Integrity, Evidence & Safeguards Protocol
## Operational Methodology & Ethical Safeguards for Discovery (Stage A)

**Document Identifier:** `PROTOCOL-SHARED-INTEGRITY-01`  
**Status:** **PROPOSED PROTOCOL — PENDING FOUNDER RATIFICATION**  
**Governing Baseline:**  
- `docs/context/Project_ORBIT_Canonical_Context_v43.md` (Commit `49263d9`, Ceiling `S-034`)  
- `docs/specifications/phase4f_managerial_utility_proving_specification_v2.md` (Commit `f2bc3cd`, `SPEC-PHASE-4F-02`)  
**Scope Applicability:** Shared protocol governing both **Track A** (Engineering Review) and **Track B** (Non-Engineering Workflow) discovery.  
**Execution Status:** **NO DISCOVERY EXECUTION AUTHORIZED**  

---

## 1. Purpose & Relationship to Gate 1

This protocol establishes the common scientific, epistemic, and ethical safeguards governing all discovery research conducted under Project ORBIT Gate 1. 

ORBIT operates two independent discovery tracks:
- **Track A:** Engineering Review Managerial Utility.
- **Track B:** Independent Non-Engineering Workflow Discovery.

While each track maintains independent research objectives, participant profiles, interview questions, hypotheses, and falsification criteria, both tracks must adhere to identical standards of **evidence integrity, participant protection, neutral inquiry, and data minimization**.

> **Proportionality Principle for Stage A:**  
> Gate 1 is strictly an unaided problem-discovery phase (Stage A). It requires **zero system access, zero API tokens, zero data exports, zero audio/video recordings, and zero collection of confidential business data**. The safeguards defined in this protocol are strictly calibrated for 30–45 minute conversational interviews and written notes. All technical data-ingestion runbooks, credential handling, and server storage policies are formally deferred to Stage C.

---

## 2. Research Integrity & Anti-Leading Controls

To prevent researchers from manufacturing artificial validation or biasing participants toward ORBIT's product hypotheses, all discovery interactions must adhere to strict anti-leading invariants.

### 2.1 Prohibited Interviewer Behaviors
During any discovery interaction, the researcher is strictly prohibited from:
1. **Leading the Witness:** Asking questions that presume friction, inefficiency, cross-system discrepancies, or dissatisfaction exist (e.g., *“How painful is reconciling Jira and GitHub?”* or *“Don't purchase orders often get delayed by ERP sync issues?”*).
2. **Solution Priming:** Introducing Project ORBIT, its proposed software architecture, rule catalogs, candidate blind spots (`XB-01`, `XB-02`, `XB-03`), AI narration, or automated review concepts before or during unaided discovery.
3. **Correcting or Challenging:** If a participant describes a process that contradicts ORBIT’s assumptions (e.g., an EM stating *“I never inspect pull requests during review prep; our sprint board is 100% accurate”* or a procurement lead stating *“Our ERP handoff has zero lag”*), the researcher must accept and record this statement as primary evidence. Challenging or reframing participant reality is forbidden.
4. **Demonstrating or Pitching:** Showing sample artifacts, prototypes, slides, mockups, or screenshots during Step-1 discovery conversations.
5. **Commercial Prospecting:** Discussing pricing, future product tiers, commercial contracts, deployment timelines, or feature requests.
6. **Normative Evaluation:** Praising, criticizing, or grading the participant’s operational maturity, tooling choices, or management rigor.

### 2.2 Neutral Inquiry Discipline
- All initial workflow questions must be open-ended and anchored to a specific, recently completed operating cycle (e.g., *“Walk me through the last review/reconciliation you prepared from start to finish”*).
- Follow-up probes must be observational and descriptive: *“What did you look at next?”*, *“Who was involved in that step?”*, *“What happened after that was decided?”*.
- The participant must be explicitly invited to state if a workflow is smooth, non-problematic, or well-served by existing tools: *“If this part of the process works well and is not a headache, that is equally helpful to understand.”*

### 2.3 Recording Negative & Falsifying Evidence
Negative evidence is as critical to project governance as positive findings:
- If a participant reports that their current tools and workarounds are completely adequate, record the statement verbatim.
- If an expected problem domain (e.g., cross-system mismatch) is not mentioned unprompted, log its unprompted absence.
- If a participant identifies pain in an area completely outside ORBIT's addressability (e.g., interpersonal conflict, executive priority thrash, organizational politics), log this as evidence against the cross-system evidence wedge hypothesis.

---

## 3. Dual Evidence Architecture: Claim Status vs. Evidence Provenance

To eliminate epistemic ambiguity and prevent researcher inferences from being treated as customer facts, Project ORBIT enforces two independent, orthogonal classification dimensions for all research data.

```text
┌────────────────────────────────────────────────────────────────────────────┐
│                  ORTHOGONAL RESEARCH EVIDENCE TAXONOMY                     │
├────────────────────────────────────────┬───────────────────────────────────┤
│    DIMENSION 1: EVIDENCE PROVENANCE    │    DIMENSION 2: CLAIM STATUS      │
│      (Where the information came from) │      (Canonical Epistemic State)  │
├────────────────────────────────────────┼───────────────────────────────────┤
│ • Participant-Reported                 │ • Canonical Fact                  │
│ • Directly Observed                    │ • Customer-Validated Discovery    │
│ • Documentary                          │ • Customer-Supported Working Hyp. │
│ • System-Derived                       │ • Engineering Candidate Signal    │
│ • Researcher-Inferred                  │ • Unvalidated Hypothesis          │
└────────────────────────────────────────┴───────────────────────────────────┘
```

### 3.1 Dimension 1: Evidence Provenance Categories
Provenance defines the physical or observational source of the data point. Provenance categories are non-ordinal and do **not** imply confidence or validity:
1. **Participant-Reported (`PROV-REP`):** Information communicated verbally by the participant during an interview (e.g., self-reported preparation times, recalled friction, personal opinions). Subject to recall bias, social desirability, and recency effects.
2. **Directly Observed (`PROV-OBS`):** Information observed firsthand by the researcher during an active workflow session (e.g., watching a manager navigate three specific browser tabs, observing the exact elapsed time taken to assemble an agenda).
3. **Documentary (`PROV-DOC`):** Information extracted directly from existing artifacts, templates, written policies, or meeting agendas shared or inspected (e.g., standard review checklist, spreadsheet template).
4. **System-Derived (`PROV-SYS`):** Machine-generated audit logs, source control timestamps, ticket status histories, or database records (e.g., historical commit SHAs, Jira change histories).
5. **Researcher-Inferred (`PROV-INF`):** Analytical deductions, syntheses, cross-participant comparisons, or interpretations formulated by the researcher. Must never be presented as primary participant evidence.

### 3.2 Dimension 2: Canonical Epistemic Claim Taxonomy
Every synthesized claim, finding, or summary statement produced from discovery must be classified under the canonical 5-level taxonomy:
1. **`[CANONICAL FACT]`:** Established foundational reality verified by source records, committed decisions (`S-001`–`S-034`), or formal contract definitions.
2. **`[CUSTOMER-VALIDATED DISCOVERY]`:** Direct operational behavior or friction observed and validated across independent practicing participants without researcher prompting or leading.
3. **`[CUSTOMER-SUPPORTED WORKING HYPOTHESIS]`:** Plausible operational patterns supported by initial discovery conversations, but pending systematic multi-participant validation.
4. **`[ENGINEERING CANDIDATE SIGNAL]`:** Deterministic algorithmic findings or rule outputs (e.g., `ORBIT-XB-01`, `XB-02`, `XB-03`) generated in engineering test environments; explicitly unvalidated as customer value until confirmed by practicing users.
5. **`[UNVALIDATED HYPOTHESIS]`:** Foundational product, market, or architectural assumptions currently lacking empirical customer evidence.

### 3.3 Orthogonality Invariant
Provenance and claim confidence must never be conflated:
- A statement by a participant is *Participant-Reported* provenance; it is an *Unvalidated Hypothesis* regarding general market reality, and a *Customer-Reported Experience* regarding their individual team.
- A single participant reporting that `XB-01` occurs does **not** convert `XB-01` into a `[CUSTOMER-VALIDATED DISCOVERY]`.
- All research summaries must cite both dimensions explicitly (e.g., `[CUSTOMER-SUPPORTED WORKING HYPOTHESIS | PROV-REP]`).

---

## 4. Proportional Participant Safeguards (Stage A)

Stage A discovery is strictly conversational. To ensure participants can share operational realities without compromising organizational confidentiality, strict boundaries are enforced.

### 4.1 Boundary Invariants
1. **Written Notes Only:** Interviews are documented solely via manual, written note-taking by the researcher.
2. **Zero Audio / Video Recording:** No audio recording, video recording, screen recording, or automated meeting-transcription bots (e.g., Otter.ai, Gong, Fireflies) may be used.
3. **Zero System Access:** Researchers must not request, accept, or use API tokens, login credentials, screen-sharing permissions, or database connections.
4. **Zero Data Ingestion:** No source code, customer databases, employee personally identifiable information (PII), or proprietary financial tables may be exported or ingested.
5. **No Participant Confidential Material:** Participants are instructed in advance to describe workflows generically and avoid sharing confidential company names, customer identities, individual salaries, or proprietary business logic.

### 4.2 Comprehensive Discovery Data Inventory
To ensure complete visibility into what data exists, where it is stored, and what must be purged upon withdrawal or retention expiration, Project ORBIT maintains an explicit 11-category data inventory:
1. **Raw Handwritten / Typed Notes:** Primary notes taken during or immediately following discovery sessions.
2. **Name-to-Code Mapping Files / Tables:** The lookup table connecting participant real identities (name, title, employer, contact email) to research pseudonyms (`Cohort-EM-xx`, `Cohort-OPS-xx`).
3. **Working Synthesis Drafts:** Intermediate notes, thematic clusters, candidate cross-case comparisons, and preliminary write-ups.
4. **Finalized Synthesis Reports:** Formal Gate 1 research synthesis documents summarizing qualitative findings, verified patterns, and falsifications.
5. **Outreach Emails / Messages:** Direct initial communications sent to prospective participants via email or professional platforms.
6. **Participant Replies & Correspondence:** Written responses, scheduling exchanges, and clarifications received from participants.
7. **Calendar Entries & Meeting Invites:** Calendar metadata, event invitations, attendee lists, and meeting logs.
8. **Internal Team Communications Discussing Participants:** Chat logs, Slack threads, or email messages referencing participant interactions, candidate scheduling, or anecdotal observations.
9. **Local Backups & Archive Copies:** Any authorized offline snapshot or archive copy of research materials.
10. **Autosave Files & Text Editor Temporary Files:** Editor cache, swap files (`.swp`, `~`), autosave buffers, and temporary local scratchpad files created during note-taking.
11. **Trash / Recycle Bin Contents:** Deleted files residing in the operating system trash or recycle bin before permanent purges.

### 4.3 Pseudonymisation Discipline & Re-Identification Controls
- **Pseudonymisation, Not Anonymity:** Research records are strictly **pseudonymised, not anonymous**. The researcher retains a re-identification key in the separate mapping file to enable participant follow-up or withdrawal requests.
- **Separation of Keys:** The mapping file must be stored in a physically and logically separated directory from the research notes, protected with independent encryption or access controls.
- **No External Data Combination:** Research notes and pseudonymised records must never be combined with external datasets, public professional profiles, or corporate directories that could allow statistical re-identification.
- **Key Destruction Horizon:** The mapping key is permanently destroyed at the 6-month retention mark, at which point pseudonymised records become permanently un-linkable.

### 4.4 Local Workstation Storage Baseline Controls
All research data must reside on the researcher's local primary workstation subject to the following mandatory security controls:
1. **Encrypted Local Volume:** All notes, mapping keys, and drafts must be stored on a volume encrypted with industry-standard full-disk encryption (BitLocker with TPM, Apple FileVault 2, or Linux LUKS).
2. **No Automatic Cloud Backup / Synchronization:** The research directory must be explicitly excluded from automatic cloud synchronization services (e.g., iCloud Drive, Dropbox, Google Drive, OneDrive). Sync clients must be disabled or folder paths explicitly blacklisted.
3. **No Email Attachments of Raw Data:** Raw notes, mapping tables, and draft observation records must never be attached to emails or transmitted over unencrypted communication channels.
4. **No Meeting Bots or Automated Add-ons:** No meeting transcription bots, recording plugins, or browser extensions (e.g., Otter.ai, Gong, Fireflies, Grain) may be active during or attached to calls.
5. **Mandatory Screen Lock:** Researcher workstations must enforce an automatic screen lock after $\le 5$ minutes of inactivity and require password/biometric re-authentication.
6. **Single Designated Machine:** All research data must remain restricted to a single primary workstation; copying data across personal laptops, tablets, or secondary devices is prohibited.

### 4.5 Offline Backup Policy & Explicit Security Trade-Off
- **Authorized Backup Limit:** At most one (1) offline backup of research data is permitted.
- **Backup Format:** Must be stored as an encrypted container (e.g., password-protected VeraCrypt volume, encrypted DMG, or LUKS-encrypted external USB drive).
- **Documented Trade-Off:** The project recognizes and accepts the explicit trade-off between **data loss prevention** (protecting research records against local disk hardware failure) and **expanded attack surface** (creating a secondary physical data repository). To minimize this trade-off, the offline backup must remain disconnected (cold) except during explicit backup operations and must be securely wiped concurrently with workstation records.

---

## 5. Informed Consent & Voluntary Participation

### 5.1 Informed Consent Requirements
Before initiating any Step-1 discovery conversation, the participant must receive, review, and confirm a plain-language disclosure covering:
1. **Research Identity & Context:** Research is conducted under the working project name Project ORBIT, focused on understanding workflow coordination and recurring operating reviews.
2. **Explicit Goal:** Learning how professionals prepare for and follow up on recurring reviews; understanding friction, tools, and workarounds.
3. **No Commercial Obligation:** No product is being sold, demoed, or trialed.
4. **Independent & Uncoerced:** Participation is 100% voluntary.
   - For *external participants*: No financial incentives that create commercial obligations; participation is freely given.
   - For *internal colleagues*: Explicit written guarantee that declining to participate, ending early, or providing negative feedback carries zero employment, evaluation, compensation, or project-assignment consequences.
5. **Right to Withdraw:** The participant may decline to answer any question, pause the conversation, or terminate participation at any point.

### 5.2 Participant Withdrawal Rights & 2-Business-Day Target
- **Unconditional Right to Withdraw:** Participants maintain the absolute right to decline questions, terminate an interview, or withdraw from the study at any time prior to, during, or after participation.
- **Turnaround Time:** Upon receipt of a withdrawal request via email or message, the researcher executes a complete purge of the participant's data within an operational target of **two (2) business days**.
- **Operational Target, Not Legal SLA:** This 2-business-day timeline is an operational performance target for research governance; it is not a legally binding contractual SLA.
- **Scope of Deletion:** Deletion encompasses:
  1. Raw written and typed interview notes (local disk secure erasure).
  2. Working drafts and intermediate session records (local disk secure erasure).
  3. The participant's corresponding entry in the name-to-code mapping table (local disk secure erasure).
  4. Purging the corresponding record from the single encrypted offline backup (local secure erasure).
  5. Platform-hosted records: outreach messages, participant replies, calendar entries/invites, and internal team communications discussing the participant are deleted at the platform level (including provider trash/bin purge).
  6. Emptying local OS trash/recycle bins and editor temporary cache files.
- **Retained Synthesis Findings Handling:** If the participant withdraws *after* the Gate 1 synthesis report has been formally completed and signed off, aggregated high-level findings and anonymized thematic patterns cannot be retroactively excised from published governance records. However, all underlying raw notes, drafts, mapping keys, and backups are immediately destroyed, permanently breaking any possibility of re-identification.
- **Upfront Participant Disclosure:** This policy and its bounds must be clearly communicated to participants in the one-page disclosure sheet prior to the interview.

---

## 6. Data Retention Horizon & Secure Deletion Runbook

### 6.1 Retention Horizon: 6 Months Post-Synthesis Sign-Off or 9 Months from Interview Date
- **Retention Clock & Hard Fallback Cap:** The primary retention clock commences on the exact calendar day when the Gate 1 Discovery Synthesis Report receives formal founder sign-off. All raw interview notes, session records, working drafts, and the name-to-code mapping key must be permanently deleted at **six (6) calendar months following synthesis sign-off, or nine (9) calendar months from the individual interview date, whichever occurs first**.
- **Background Track B Data Handling:** If Track B continues in the background after Track A administrative closure under the 8-week rule, background Track B raw notes follow the same **6-month post-Track-B-closure or 9-month-from-interview hard cap (whichever occurs first)**. Indefinite retention of raw data is strictly prohibited under all circumstances.
- **Purpose of Horizon:** Allows sufficient time for auditability, cross-case verification, and synthesis validation during Gate 1 review and early Stage B planning, while establishing an immutable, bounded longstop against indefinite data hoarding even if synthesis is delayed.
- **Calendar Deletion Date:** Upon formal sign-off of the synthesis report (and upon interview logging for the 9-month fallback ceiling), the founder and researcher must calculate and record the exact calendar deletion dates in the project governance record.

### 6.2 Protection of Retained Synthesis Findings & Re-Identification Multi-Factor Checks
While raw notes and mapping keys are destroyed at 6 months, synthesized qualitative findings may be retained in project governance archives. To ensure retained findings never compromise participant confidentiality:
- **Multi-Factor Re-Identification Risk Audit:** Prior to signing off on any synthesis report, the researcher must perform a multi-factor combination check. If combining several non-identifying attributes (e.g., specific sub-industry + precise company headcount + unique combination of niche tools + specific publicized operational outage) could allow a third party to pinpoint the participant or company, the details must be generalized.
- **Incident Generalization:** Unique or highly specific operational incidents must be generalized (e.g., *“a billing mismatch in a legacy payment gateway”* rather than *“a July 14th failure in custom Stripe-to-SAP middleware affecting enterprise tier renewals”*).

### 6.3 Secure Deletion Procedure & Governance Verification
Upon expiration of the retention horizon (or upon participant withdrawal):
1. **Local Technology-Specific Deletion (Inventory Items 1–3, 9–11):**
   - **Linux:** Secure overwriting using `shred` (e.g., `shred -u -z -n 3 <filepath>`) or `srm`.
   - **macOS:** Cryptographic erasure of encrypted APFS sparse bundles or secure volume formatting.
   - **Windows:** Volume-level wiping or `cipher /w:<directory>`.
2. **Platform-Level Deletion (Inventory Items 5–8):**
   - Outreach messages, participant replies, calendar entries/invites, and internal team discussion messages must be deleted at the platform level, including explicitly purging provider trash/bin folders.
3. **Backup Purge:** The single offline encrypted backup volume must be mounted, the target files securely purged using the technology-specific procedure, or the entire container reformatted/re-encrypted if all Gate 1 data is being expired.
4. **Temporary & Cache Cleansing:** Purge editor swap/autosave files (`~`, `.swp`) and immediately empty OS trash/recycle bins.
5. **Governance Deletion Log Entry:** The researcher must record a formal entry in `docs/governance/` documenting:
   - Date and time of deletion.
   - Specific files and inventory categories purged (distinguishing local disk vs. platform deletion).
   - Deletion method/tooling executed.
   - Confirming signature and timestamp.

---

## 7. Strict Separation: Step 1 Discovery vs. Step 2 Sample Walkthroughs

To prevent premature solution priming, a strict procedural and temporal firewall separates Step-1 problem discovery from Step-2 sample artifact reviews.

```text
┌────────────────────────────────────────────────────────────────────────────┐
│                    STAGED PROCEDURAL FIREWALL                              │
├────────────────────────────────────────┬───────────────────────────────────┤
│ STEP 1: UNAIDED DISCOVERY CONVERSATION │ STEP 2: SAMPLE ARTIFACT REVIEW    │
│ (Covered under Stage A Authorization)  │ (Deferred to Stage B Authoriz.)   │
├────────────────────────────────────────┼───────────────────────────────────┤
│ • Focus: Current operating reality     │ • Focus: Evaluator comprehensibil.│
│ • Zero mention of ORBIT solution       │ • Walkthrough of public benchmark │
│ • Zero sample artifacts shown          │ • Separate session / follow-up    │
│ • No prototype output or screenshots   │ • Explicitly deferred until       │
│ • Open exploration of friction         │   Stage B leadership approval     │
└────────────────────────────────────────┴───────────────────────────────────┘
```

1. **Step-1 Purity:** During the initial 30–45 minute discovery conversation, the researcher must **never** display or describe ORBIT’s proposed review artifacts, mention Jira+GitHub rule outputs, or introduce the concept of automated review preparation.
2. **Step-2 Deferral:** Step-2 sample reviews (e.g., walking through public Apache Flink benchmark outputs) require separate **Stage B Leadership Authorization**. They must never be bundled into the initial discovery meeting.
3. **Preservation of Benchmark Samples:** Both historical Flink samples (`phase4f_em_sample_review_engine_generated.md` and `phase4f_em_participant_brief.md`) are preserved for future Stage B reference. Neither may be sent with Step-1 outreach materials.

---

## 8. Deferral of Stage C Technical Data-Handling Protocols

For absolute clarity, the following technical capabilities, access models, and operational runbooks are **STRICTLY DEFERRED** and are **NOT** operationalized during Stage A Gate 1:
- **Tier 2 Scoped Manual Exports:** Scripted JQL exports, CSV extraction templates, and upload parsing runbooks.
- **Tier 3 / Tier 4 API Access:** Read-only OAuth tokens, GitHub PATs, and Jira Cloud credentials.
- **Live Connector Testing:** Execution of `SPEC-CONNECTOR-PROVING-01` or any live network interaction with Atlassian Cloud or GitHub APIs.
- **Server Infrastructure:** Multi-tenant database storage, enterprise SSO, automated data retention pipelines, or encryption key management.

These items remain research prerequisites that must be formally designed and authorized under **Stage C** prior to any live technical trial.

---

## 9. Operational Prerequisites & Governance Ratification Baseline

The operational parameters below represent the finalized governance baseline for Project ORBIT Stage A Discovery, subject to single-founder authorization in `DELIV-04` (`docs/governance/gate_1_discovery_authorization_record.md`):

| Prerequisite / Policy Parameter | Finalized Governance Baseline | Implementation Mechanism |
| :--- | :--- | :--- |
| **Stage A Consent & Disclosure Wording** | Plain-language disclosure detailing pseudonymisation, zero system access, and voluntary terms | Communicated in outreach and verified prior to interviews (Section 5). |
| **Participant Withdrawal Target** | 2 business days operational target for raw notes, drafts, mapping entry, offline backup, and platform purge | Standard operating target; local disk/backup secure erasure and platform-level message/invite purge (Section 5.2). |
| **Data Retention Duration** | 6 calendar months post-synthesis sign-off or 9 calendar months from interview date (whichever occurs first; covers background Track B) | Calendar deletion dates recorded; local secure erasure and platform-level purges logged with signatures (Section 6.1, 6.3). |
| **Workstation & Backup Controls** | Full-disk encryption, no cloud sync, no email attachments, single designated machine, max 1 encrypted offline backup | Audited and enforced prior to first participant interview (Sections 4.4, 4.5). |
| **Participant Quotas & Composition** | Track A: initial 3 external EMs (planning band 3–5, max $N \le 6$); Track B: 3–5 operational leads across distinct functions | Defined in `PROTOCOL-TRACK-A-01` and `PROTOCOL-TRACK-B-01`; rehearsals internally without gate impact. |
| **Track Activation Decoupling** | Tracks operate independently; 8-week administrative closure rule for Track B (with 9-month retention cap) | Track A proceeds without waiting for Track B; Track B can close administratively at 8 weeks. |
| **Stage B Public Artifact Selection** | Vetted Apache Flink engine-generated review artifact preserved | Staged behind formal Stage B founder authorization firewall (Section 7). |

---

*PROTOCOL-SHARED-INTEGRITY-01: Shared Research Integrity, Evidence & Safeguards Protocol*
