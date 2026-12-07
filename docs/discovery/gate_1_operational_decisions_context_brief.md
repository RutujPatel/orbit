# Project ORBIT — Gate 1 Operational Decisions Context Brief
## Standalone Founder Review & Decision Context Dossier

**Document Identifier:** `BRIEF-GATE-1-OPS-DECISIONS-01`  
**Target Audience:** Project Leadership & Founder  
**Document Nature:** Informational Review & Decision-Briefing Document (*NOT an Authorization Instrument*)  
**Governing Context Baseline:**  
- [`Project_ORBIT_Canonical_Context_v43.md`](file:///home/tecblic/orbit/docs/context/Project_ORBIT_Canonical_Context_v43.md) (Commit `49263d9`, Decision Ceiling `S-034`)  
- [`phase4f_managerial_utility_proving_specification_v2.md`](file:///home/tecblic/orbit/docs/specifications/phase4f_managerial_utility_proving_specification_v2.md) (Commit `f2bc3cd`, `SPEC-PHASE-4F-02`)  
- [`gate_1_discovery_authorization_record.md`](file:///home/tecblic/orbit/docs/governance/gate_1_discovery_authorization_record.md) (`RECORD-GATE-1-01`)  
**Current Governance Status:** **OPERATIONAL PARAMETERS FINALIZED — PENDING REVIEW & RATIFICATION VIA SINGLE-FOUNDER PROCESS**  
**Execution Authority Status:** **NOT GRANTED — STRICTLY ZERO DISCOVERY EXECUTION AUTHORIZED**  

---

## 1. Executive Summary & Purpose

### 1.1 Purpose of This Brief
This context brief consolidates the five operational decisions established for **Project ORBIT Gate 1 (Stage A Problem Discovery)**. It explains the exact operational parameters, the context and problem statements behind each decision, the documented and design reasoning, evaluated alternatives and trade-offs, operational implications, and protective safeguards.

Its explicit purpose is to enable the **Project Founder** to conduct an independent, rigorous, and informed review of the proposed Gate 1 discovery framework—with full visibility into why each decision was shaped the way it was—without requiring the reconstruction of history from conversation logs or reading across multiple underlying protocol deliverables.

> **CRITICAL GOVERNANCE INVARIANT:**  
> This brief is **strictly an informational and decision-support instrument**. It conveys **zero authorization** to recruit participants, issue invitations, schedule conversations, access systems, or execute research. Formal execution authority requires completing the structured four-step single-founder authorization process and executing the signature block in [`RECORD-GATE-1-01`](file:///home/tecblic/orbit/docs/governance/gate_1_discovery_authorization_record.md).

---

## 2. Opening Context: The ORBIT Thesis & Gate 1 Discovery

### 2.1 What Project ORBIT Is Investigating
Throughout Passes 1 through 5, Project ORBIT focused on foundational, deterministic evidence engineering: assembling data from disparate engineering sources (initially Jira and GitHub), preserving entity identity across boundary transitions, enforcing temporal alignment, maintaining immutable provenance markers, and testing deterministic cross-system state rules (`XB-01` through `XB-03`) against large-scale historical benchmarks (e.g., Apache Flink, Apache Kafka, TrueTenant).

In **Phase 4F**, Project ORBIT transitions from offline algorithmic proving to testing its foundational product thesis:
> **The Core ORBIT Thesis:** In complex, collaborative work environments, substantial friction, delayed handoffs, operational blind spots, and misallocated effort stem from fragmented context and uncoordinated cross-system records. Reconstructing evidence-backed cross-system state provides authentic managerial and operational utility.

### 2.2 Why Gate 1 (Stage A) Discovery Exists
Under committed specification `SPEC-PHASE-4F-02`, Phase 4F is divided into three strictly gated stages:
1. **Stage A (Step 1 — Problem Discovery):** Pure unaided conversational discovery examining current operational reality, prep routines, time spent, friction points, and existing workarounds without pitching products or showing solutions.
2. **Stage B (Step 2 — De-Identified Sample Review):** Structured walkthrough of synthetic or public historical sample artifacts (e.g., Apache Flink review packs) to test whether structured cross-system evidence displays provide perceived utility.
3. **Stage C (Technical Data-Handling Proving):** Proving scoped data access, manual exports, read-only connectors, and privacy controls against live systems.

**Gate 1 governs Stage A only.** Its purpose is to validate or falsify the existence and severity of the underlying problem *before* any software interface is designed, any commercial product wedge is chosen, or any participant data is ingested.

### 2.3 Why Discovery Must Not Be Solution Selling or Product Validation
If discovery interviews are conducted by pitching an automated "evidence engine," walking through software mockups, or asking hypothetical questions (*"Would you buy a tool that automatically reconciles Jira and GitHub?"*), participants inevitably exhibit courtesy bias, aspirational acquiescence, or superficial feature requests. 

Gate 1 is designed as pure empirical inquiry:
- **Zero Demonstrations:** Researchers are prohibited from displaying ORBIT review artifacts or software mockups.
- **Zero Commercial Commitment:** No pricing discussions, product pledges, or pilot commitments.
- **Anchor to Real History:** Questions force participants to reconstruct their *last completed operating cycle* step-by-step rather than describing idealized processes.

### 2.4 Why Research Independence Between Track A and Track B Matters
Canonical Context v43 Section B mandates testing ORBIT’s thesis through two parallel, distinct tracks:
- **Track A (Engineering Management Review):** Tests whether engineering managers experience genuine friction preparing for and conducting recurring reviews due to cross-system record discrepancies and follow-through gaps (including Jira, GitHub, and adjacent engineering tools, explored neutrally without leading).
- **Track B (Independent Non-Engineering Workflows):** Tests whether similar evidentiary disconnects cause significant friction in recurring business operations outside software development (e.g., procurement, vendor reconciliation, order-to-cash, billing).

Track independence prevents engineering assumptions from contaminating non-engineering exploration. Track B researchers are strictly forbidden from using software engineering terminology (e.g., *sprints, pull requests, commits, tickets, CI/CD*) or assuming that ticket-like tracking tools represent the universal model of business coordination.

---

## 3. Consolidated Decision Summary

The table below outlines the five operational decisions recorded in [`RECORD-GATE-1-01`](file:///home/tecblic/orbit/docs/governance/gate_1_discovery_authorization_record.md):

| # | Operational Dimension | Finalized Parameter | Current Governance Status | Practical Meaning & Operational Effect |
| :-: | :--- | :--- | :--- | :--- |
| **1** | **Track A Participant Scope** | **Cohort Size:** Initial 3 external EMs (planning band 3–5; conditionally expandable to $N \le 6$ external EMs only if 1 of 3 qualifies).<br>**Composition:** Min $\ge 3$ external practicing EMs; internal Tecblic EMs permitted solely for rehearsals and strictly excluded from gate count/decision. | `FINALIZED FOR RATIFICATION IN RECORD-GATE-1-01 — PENDING FOUNDER SIGNATURE` | Bounds engineering discovery to a small qualitative sample. Guarantees external validation ($\ge 3$ external EMs) while isolating internal rehearsals. |
| **2** | **Track B Scope & Breadth** | **Cohort Size:** 3–5 operational leads (max 5).<br>**Structure:** Two-wave exploration (Wave 1: three (3) completed interviews across distinct functions; Wave 2: up to 2 additional).<br>**Scope:** Open discovery across functions; zero preselected vertical.<br>**Gate Mapping:** F1–F4 mapped to canonical falsification conditions 1–11. | `FINALIZED FOR RATIFICATION IN RECORD-GATE-1-01 — PENDING FOUNDER SIGNATURE` | Explores non-engineering workflows without locking into finance or procurement prematurely; empirical candidate cases drive decisions without over-claiming split-function repeatability. |
| **3** | **Track Activation Independence** | **Model:** `DECOUPLED`. Track A and Track B activate, pace, and close independently.<br>**Administrative Rule:** 8-week closure on Track A alone if Track B $<2$ interviews. | `FINALIZED FOR RATIFICATION IN RECORD-GATE-1-01 — PENDING FOUNDER SIGNATURE` | Prevents Track A from stalling while Track B participants are sourced. Sourcing or findings in one track do not authorize the other. |
| **4** | **Data Retention Horizon** | **Raw Notes:** Mandatory deletion 6 months post Gate 1 synthesis sign-off, or 9 months from interview date (whichever occurs first; applies equally to background Track B).<br>**Inventory:** Full 11-item inventory (local secure erase for 1–3, 9–11; platform-level purge for 5–8).<br>**Storage:** Local encryption, no cloud sync, max 1 encrypted offline backup.<br>**Synthesized Findings:** Permanent retention conditioned on re-identification multi-factor check. | `FINALIZED FOR RATIFICATION IN RECORD-GATE-1-01 — PENDING FOUNDER SIGNATURE` | Caps raw notes even if synthesis stalls or Track B runs in the background; separates local disk wiping from platform-level deletion. |
| **5** | **Withdrawal Erasure Target** | **Target:** 2 business days for raw notes, drafts, mapping entry, offline backup, and platform correspondence/invites upon withdrawal. Qualified as operational target, not legal SLA. | `FINALIZED FOR RATIFICATION IN RECORD-GATE-1-01 — PENDING FOUNDER SIGNATURE` | Establishes an expedited deletion response for participant withdrawal while truthfully documenting it as manual researcher diligence. |

---

## 4. Detailed Context Behind Each Operational Decision

---

### Decision 1 — Track A Participant Scope & Composition

#### A. The Decision
- **Cohort Sizing:** Initial cohort of 3 external practicing Engineering Managers (planning band 3–5, conditionally expandable up to $N \le 6$ external EMs only if exactly 1 of the first 3 qualifies under the frozen branching rule).
- **Composition Standard:** At least 3 external practicing Engineering Managers from independent growth-stage software companies (20–150 employees, matching `S-002`).
- **Internal Script Rehearsal Role:** Internal Tecblic Engineering Managers (e.g., Warehouse Management Systems team) may participate solely to test and rehearse the interview script.
- **Strict Gate Exclusion Rule:** Internal rehearsals are strictly excluded from the external minimum count ($N=3$), the expanded cap ($N \le 6$), and the candidate advance/pause decision.

#### B. Why This Decision Was Needed
Early protocol drafts lacked explicit boundaries on how many interviews were sufficient for Gate 1 and whether internal team members could be interviewed. Without this parameter, discovery risked either expanding into an open-ended, time-consuming survey or relying on internal colleagues who might hesitate to provide negative feedback.

#### C. Reasoning Behind the Chosen Approach
- **Documented Rationale:** [`PROTOCOL-TRACK-A-01` Section 2.2](file:///home/tecblic/orbit/docs/discovery/track_a_engineering_discovery_protocol.md) notes that a small external cohort (initial 3, planning band 3–5, conditionally expandable up to $N \le 6$ on an ambiguous 1-of-3 split) provides sufficient qualitative depth to map review workflows, baseline preparation time ($T_{\text{baseline}}$), and observe discrepancy saliency without pretending to statistical survey validity.
- **Reconstructed Design Reasoning:** Requiring at least 3 external EMs ensures that observed friction is not an artifact of Tecblic’s specific internal Jira configurations or culture. Permitting internal EMs solely for script rehearsals provides an accessible, low-friction initial sanity test of the interview script before engaging external relationships, with zero risk of contaminating the decision gate.

#### D. Alternatives and Trade-offs
- *Alternative 1: Survey 20–30 EMs with quantitative questionnaires.*  
  *Trade-off:* High breadth, but low depth. Surveys capture opinions and aspirations rather than step-by-step reconstruction of actual operational behavior. Rejected in favor of qualitative depth.
- *Alternative 2: 100% external participants (prohibiting Tecblic internal rehearsals).*  
  *Trade-off:* Eliminates any internal involvement, but risks burning external participant opportunities with un-rehearsed or awkward interview timing. The approved balance isolates internal rehearsals entirely from gate counting.

#### E. What This Means Operationally
- Researcher drafts outreach for a target pool of ~8–10 external EMs to secure the initial 3 completed external sessions (and retain buffer capacity up to $N \le 6$ if the 1-of-3 expansion trigger fires).
- Internal rehearsals are labeled `REHEARSAL-INT-01`, etc., and logged in separate scratch files without gate weighting.

#### F. Safeguards and Limitations
- **Safeguard:** Written disclosure guarantees internal colleagues zero evaluation or career consequences.
- **Limitation:** Findings from 3–6 EMs cannot prove universal market demand; they serve solely as a directional falsification screen.

---

### Decision 2 — Track B Participant Scope, Functional Breadth & Gate Mapping

#### A. The Decision
- **Cohort Sizing:** 3 to 5 operational participants total (hard maximum of 5 interviews).
- **Domain Scope:** Open discovery across operational functions with **no preselected vertical**. Potential candidate areas include procurement, billing reconciliation, order-to-cash, inventory/supply chain, customer contract renewals, and service delivery.
- **Two-Wave Staged Exploration:**
  - *Wave 1 (Breadth):* Three ($3$) completed interviews across distinct operational functions.
  - *Wave 2 (Deepening or Breadth):* Up to two ($2$) additional interviews, allocated conditionally based on Wave 1 outcomes (deepening a promising function or expanding breadth).
- **Candidate Case Qualification Criteria (Mapped to Canonical Falsification Conditions):**
  - **F1 (Recurrence & Effort):** Workflow recurs at least monthly ($\ge \text{monthly}$), spans two or more independent systems ($\ge 2$ systems), and requires at least one hour of manual reconciliation per cycle ($\ge 1\text{ hr}$). Mapped to avoid **Condition 2** (*Infrequent*) and **Condition 5** (*Not Meaningfully Cross-System*).
  - **F2 (Concrete Consequence):** Observable recent instance of delay, error, or operational friction. Mapped to avoid **Condition 3** (*Insufficient Consequences*) and **Condition 1** (*Operationally Immaterial*).
  - **F3 (Workaround Strain/Failure):** Observable event where existing informal workarounds broke down, required escalation, or added cost. Mapped to avoid **Condition 4** (*Effective Low-Cost Workarounds*).
  - **F4 (Identifiable Owner):** Identifiable operational role who experiences the friction and is accountable for the workflow. Mapped to avoid **Condition 7** (*No Identifiable Operational Owner*). *(Note: Condition 8 regarding buyer/budget path is tracked separately as commercial discovery; at Gate 1, the commercial buyer path may be unknown without disqualifying the operational case).*
- **Case Qualification Rule:**
  $$\text{Qualified} \iff (\text{F1} = \text{YES}) \land (\text{F2} = \text{YES}) \land (\text{F3} = \text{YES}) \land (\text{F4} = \text{YES})$$
  *(An 'UNKNOWN' is NEVER a 'YES').*
- **Split-Function Epistemic Boundary:** If Wave 1 yields $\ge 2$ qualifying cases across *distinct* operational functions ($N=1$ per function), advancing strictly means those cases survived Stage A falsification and merit targeted follow-up validation—not that cross-company repeatability has been established.

#### B. Why This Decision Was Needed
Unlike Track A, where the workflow (engineering operating review) is tightly anchored to engineering tools, non-engineering business processes span hundreds of potential functions. Locking into a single vertical upfront risks pursuing an area where cross-system evidence is not the core bottleneck.

#### C. Reasoning Behind the Chosen Approach
- **Documented Rationale:** [`Project_ORBIT_Canonical_Context_v43.md` Section B](file:///home/tecblic/orbit/docs/context/Project_ORBIT_Canonical_Context_v43.md) mandates evaluating ORBIT's thesis outside software development. [`PROTOCOL-TRACK-B-01` Section 7](file:///home/tecblic/orbit/docs/discovery/track_b_non_engineering_discovery_protocol.md) articulates 11 distinct falsification conditions.
- **Reconstructed Design Reasoning:** Open discovery prevents premature vertical lock-in. Staging the exploration into Wave 1 (3 distinct functions) and Wave 2 (deepening a hit or testing alternatives) ensures that the research remains disciplined and bounded to at most 5 interviews total.

#### D. Alternatives and Trade-offs
- *Alternative 1: Pick one vertical upfront (e.g., Accounts Payable Invoice Matching) and interview 5 AP leads.*  
  *Trade-off:* High focus, but severe risk of picking a workflow where ORBIT’s thesis does not provide unique value, or where ERP incumbent tools already solve the problem.
- *Alternative 2: Construct a weighted domain-scoring matrix.*  
  *Trade-off:* Appears structured, but relies on arbitrary subjective weighting factors without empirical customer data. Rejected in favor of unprompted discovery and explicit falsification conditions.

#### E. What This Means Operationally
- Researcher sources operational leaders across 3 distinct functions for Wave 1.
- Each interview explores that participant's recurring reconciliation cycle against conditions F1–F4.
- If discovery reveals that discrepancies are handled adequately by a shared spreadsheet or email thread, Condition F3 fails (triggering canonical Condition 4) and the case is disqualified.

#### F. Safeguards and Limitations
- **Safeguard:** Section 7 of `PROTOCOL-TRACK-B-01` defines 11 distinct falsification conditions. An unknown is never marked as a positive confirmation.
- **Limitation:** Exploring across multiple domains means each Wave 1 interview examines a different operational process, yielding comparative breadth rather than cross-company repeatability within a single vertical.

---

### Decision 3 — Track Activation Independence & 8-Week Administrative Rule

#### A. The Decision
- **Operating Model:** `DECOUPLED`.
- **Decoupled Execution:** Track A and Track B activate independently, pace independently, and close independently. Sourcing, interviewing, and synthesis in Track A may proceed while Track B sourcing continues, and vice versa.
- **No Automatic Mutual Authorization:** Authorizing or completing one track does not automatically authorize or validate the other.
- **8-Week Administrative Closure Rule:** If fewer than 2 interviews are completed 8 weeks after the first outreach in Track B, Gate 1 may close on Track A alone, with Track B continuing independently in the background (still bounded by Decision 4's hard retention cap).

#### B. Why This Decision Was Needed
Track A leverages established developer networks and Tecblic engineering contacts, making recruitment relatively fast. Track B requires reaching into business departments where the founding team has fewer direct relationships. Mandating synchronous execution would freeze Track A while waiting for Track B sourcing.

#### C. Reasoning Behind the Chosen Approach
- **Documented Rationale:** [`Project_ORBIT_Canonical_Context_v43.md` Section B](file:///home/tecblic/orbit/docs/context/Project_ORBIT_Canonical_Context_v43.md) describes parallel proving tracks over a shared foundation.
- **Reconstructed Design Reasoning:** Decoupling execution allows early qualitative evidence in Track A without idle time. The 8-week administrative closure rule prevents Track B sourcing difficulties from indefinitely stalling project progression while preserving Track B as an ongoing exploratory effort.

#### D. Alternatives and Trade-offs
- *Alternative: Synchronous / Lock-Step Execution.*  
  *Trade-off:* Ensures both tracks complete at the exact same moment for a unified synthesis report, but forces engineering research to wait weeks while non-engineering candidates are screened. Rejected to maintain momentum.

#### E. What This Means Operationally
- Track A outreach can begin immediately upon single-founder authorization.
- When Track A completes, its synthesis report can be signed off. If Track B is still progressing, Gate 1 can close on Track A at the 8-week mark if Track B has fewer than 2 interviews completed.

---

### Decision 4 — Data Retention Horizon & Storage Safeguards

#### A. The Decision
- **Approved Retention Horizon & Hard Fallback Cap:** Raw interview notes, working drafts, and the name-to-code mapping key are deleted at **six (6) calendar months following formal sign-off of the Gate 1 synthesis report, or nine (9) calendar months from the individual interview date, whichever occurs first**. Background Track B notes following an 8-week Track A administrative closure obey the same **6-month post-Track-B-closure or 9-month-from-interview hard cap (whichever occurs first)**.
- **Governed 11-Item Data Inventory:** Explicitly governs (1) raw notes, (2) mapping keys, (3) drafts, (4) finalized reports, (5) outreach emails, (6) participant replies, (7) calendar entries, (8) team communications, (9) local backups, (10) editor cache/autosaves, and (11) OS trash bins.
- **Local vs. Platform Deletion Separation:** Technology-specific local erasure tools (`shred`/`srm`/APFS/`cipher /w`) govern local disk and backup artifacts (items 1–3, 9–11). Platform-hosted records (items 5–8) are purged at the platform level including provider trash/bin deletion.
- **Storage Baseline Controls:** Encrypted local volume (BitLocker/FileVault/LUKS), cloud sync disabled for research folder, no email attachments of raw data, no meeting bots/transcription plugins, screen lock enforced ($\le 5$ min), single designated machine.
- **Offline Backup Limit & Trade-off:** At most one (1) encrypted offline backup permitted. The trade-off between data loss prevention and expanded attack surface is explicitly acknowledged; the backup remains cold and is wiped concurrently with workstation files.
- **Retained Synthesis Re-Identification Safeguard:** Permanent retention of synthesized findings is permitted only where findings have undergone a multi-factor risk check to prevent re-identification through unique combinations of contextual metadata.

#### B. Why This Decision Was Needed
The initial protocol draft proposed retaining raw interview notes for up to 12 months without clear boundaries between raw qualitative notes and synthesized reports, and without a fallback deadline if synthesis stalled or Track B continued in the background. Furthermore, qualitative discovery notes often contain unique contextual details that make participant organizations easily re-identifiable even when direct names are stripped.

#### C. Reasoning Behind the Chosen Approach
- **Documented Rationale:** [`PROTOCOL-SHARED-INTEGRITY-01` Section 6](file:///home/tecblic/orbit/docs/discovery/shared_research_integrity_and_safeguards_protocol.md) highlights data minimization and ethical safeguards for voluntary qualitative research.
- **Reconstructed Design Reasoning:** Six months post-synthesis provides ample time for the founder to review, verify qualitative citations, audit synthesis claims, and complete Phase 4F Stage B planning, while the 9-month hard cap guarantees raw notes can never linger indefinitely if synthesis is delayed or Track B runs asynchronously.

#### D. Alternatives and Trade-offs
- *Alternative 1: Immediate raw note deletion upon synthesis completion (e.g., 7 days).*  
  *Trade-off:* Maximum privacy protection, but makes forensic auditing impossible if a synthesis claim is questioned.
- *Alternative 2: Unconditional permanent retention of synthesized notes.*  
  *Trade-off:* Retains all research history, but risks exposing participant identities through unique contextual metadata. The approved safeguard strikes the correct balance: permanent retention is permitted, but conditional on robust generalization.

#### E. What This Means Operationally
- Raw notes are pseudonymised immediately (`Cohort-EM-xx`, `Cohort-OPS-xx`) and stored on an encrypted local workstation volume.
- At the earlier of 6 months post-synthesis sign-off or 9 months from the interview date, the researcher executes local secure deletion (items 1–3, 9–11), platform-level deletion and trash purge (items 5–8), and records a formal deletion log entry in `docs/governance/`.

---

### Decision 5 — Participant Withdrawal Erasure Target

#### A. The Decision
- **Operational Deletion Target:** Permanent deletion of raw notes, session drafts, mapping table entry, offline backup copy, and platform-hosted correspondence/invites within **two (2) business days** of receiving a withdrawal request.
- **Operational Target Qualification:** This 2-business-day timeline is an operational standard for researcher conduct; it is not a legally binding contractual SLA.
- **Scope of Deletion:** Deletion encompasses local files (raw notes, working drafts, mapping key entry, offline backup, editor cache, and OS trash) plus platform-level deletion and trash purge of outreach messages, replies, calendar entries, and internal participant discussion messages.
- **Retained Synthesis Handling:** If withdrawal occurs after the synthesis report is signed off, aggregated high-level findings in archived reports cannot be retroactively excised, but all raw materials, correspondence, and mapping keys are permanently destroyed.
- **Upfront Participant Disclosure:** Communicated clearly in participant outreach and disclosure materials prior to scheduling.

#### B. Why This Decision Was Needed
Voluntary research requires a credible, predictable mechanism for participants to withdraw their data. Without a defined timeline and scope across both local files and messaging/calendar platforms, withdrawal procedures remain vague and legally vulnerable.

#### C. Reasoning Behind the Chosen Approach
- **Documented Rationale:** [`PROTOCOL-SHARED-INTEGRITY-01` Section 5.2](file:///home/tecblic/orbit/docs/discovery/shared_research_integrity_and_safeguards_protocol.md).
- **Reconstructed Design Reasoning:** A 2-business-day target provides sufficient operational runway for a human researcher to manually locate and purge files across the local machine, offline backup, mapping table, and email/calendar platforms, without falsely claiming automated instant deletion.

#### D. Alternatives and Trade-offs
- *Alternative 1: Instant / 24-hour automated deletion SLA.*  
  *Trade-off:* Sets an unrealistic legal expectation for a project that lacks automated data infrastructure. Rejected in favor of an honest, achievable operational target.
- *Alternative 2: Deletion within 30 days (standard GDPR timeline).*  
  *Trade-off:* Legally compliant, but unnecessarily slow for a lightweight qualitative study with small cohorts. 2 business days builds participant trust.

---

## 5. Synthesis: How the Five Decisions Form an Integrated Research Architecture

```mermaid
graph TD
    subgraph SizingAndComposition["Cohort & Scope (Decisions 1 & 2)"]
        D1["Decision 1: Track A<br>Initial 3 External EMs (Band 3–5; Max N<=6)<br>Internal Rehearsals Excluded"]
        D2["Decision 2: Track B<br>3–5 Ops Leads across Functions<br>Wave 1: 3 Distinct + Wave 2: <=2<br>F1–F4 Mapped to Canonical"]
    end

    subgraph GovernanceAndPacing["Operating Rhythm (Decision 3)"]
        D3["Decision 3: Decoupled Activation<br>Independent Pacing & Closure<br>8-Week Admin Closure Rule"]
    end

    subgraph PrivacyAndEthics["Safeguards & Privacy (Decisions 4 & 5)"]
        D4["Decision 4: Retention Horizon<br>6 Mo Post-Synthesis / 9 Mo Hard Cap<br>11-Item Inventory (Local + Platform Purge)<br>Re-Identification Multi-Factor Check"]
        D5["Decision 5: Withdrawal Target<br>2 Business Days Operational Target<br>Upfront Disclosure"]
    end

    D1 & D2 --> D3
    D3 --> ExecutionPurity["Epistemic Purity<br>& Falsifiability"]
    D4 & D5 --> ParticipantTrust["Participant Autonomy<br>& Trust"]
    ExecutionPurity & ParticipantTrust --> CredibleV0["Credible V0 Decision Basis"]
```

### 5.1 Systemic Balance Across Key Priorities

1. **Depth vs. Statistical Representation:** Decisions 1 and 2 deliberately choose small cohorts. This enables deep, chronological operational reconstruction without making unsupported claims of statistical representation.
2. **Focus vs. Open Exploration:** Decision 1 anchors Track A to a known, specific workflow (Engineering Review prep), while Decision 2 keeps Track B completely open across functions. This balances deep validation of ORBIT's primary hypothesis against broad discovery of alternative business applications.
3. **Pacing vs. Independence:** Decision 3 (Decoupled Activation) allows Track A to move forward without waiting for non-engineering sourcing, but strictly prevents Track A's conclusions from prejudging Track B. The 8-week administrative rule prevents indefinite stalls.
4. **Research Utility vs. Privacy Protection:** Decision 4 (Retention) and Decision 5 (Withdrawal) work together to minimize participant data footprints. By capping raw notes at six months post-synthesis (with a 9-month hard cap from interview date), enforcing an expedited 2-business-day withdrawal target across local and platform records, and conditioning permanent findings on non-re-identifiability, the protocol guarantees that ORBIT does not become a repository of toxic or identifiable enterprise records.
5. **Falsification vs. Confirmation:** Decisions 1 and 2 operate directly against explicit falsification frameworks (4 conditions in Track A, 11 conditions in Track B). The entire structure is weighted toward discovering if ORBIT's thesis is *unnecessary, immaterial, or unviable* before committing capital.

---

## 6. Explicit Authorization Boundaries: What Gate 1 Does and Does Not Authorize

To prevent scope creep, miscommunication, or premature technical action, the boundaries of Gate 1 are explicitly codified:

### 6.1 What These Decisions Establish

* Finalized parameters for participant cohort sizing, composition, domain openness, and operational execution.
* Clear privacy and data retention standards for researcher conduct.
* A fully prepared protocol package ready for formal single-founder ratification.

### 6.2 What These Decisions Do NOT Authorize

The recorded decisions do **NOT** authorize any of the following activities:

```text
┌─────────────────────────────────────────────────────────────────────────────┐
│                       STRICTLY UNAUTHORIZED ACTIVITIES                      │
├─────────────────────────────────────────────────────────────────────────────┤
│ ❌ NO participant recruitment, outreach, invitations, or scheduling         │
│ ❌ NO conducting interviews or collecting participant evidence              │
│ ❌ NO execution of Stage B (Sample Review walkthroughs)                     │
│ ❌ NO execution of Stage C (Technical data handling, tokens, API access)   │
│ ❌ NO connector development or live network testing (SPEC-CONNECTOR-PROVING) │
│ ❌ NO code modifications in src/shadow_orbit/ (Semantic freeze at 6d82d12)  │
│ ❌ NO test harness or qualification changes in tests/                       │
│ ❌ NO commercial pricing, packaging, or product wedge commitments          │
│ ❌ NO Git staging (git add), commits, pushes, or branch changes             │
│ ❌ NO creation of decision S-035 (Ceiling strictly locked at S-034)         │
└─────────────────────────────────────────────────────────────────────────────┘
```

**Single-Founder Ratification Invariant:** Protocol preparation conveys **zero execution authority**. Discovery activities remain completely frozen until the **Project Founder executes the four-step authorization process and signs Section 7 of [`RECORD-GATE-1-01`](file:///home/tecblic/orbit/docs/governance/gate_1_discovery_authorization_record.md)**.

---

## 7. Neutral Review & Scrutiny Framework for Founder Authorization

The following eight (8) neutral review questions are embedded in [`RECORD-GATE-1-01`](file:///home/tecblic/orbit/docs/governance/gate_1_discovery_authorization_record.md) to guide the founder through a structured self-audit before authorization:

### On Participant Scope (Decision 1 & Decision 2)

1. *Is an initial cohort of 3 external practicing Engineering Managers (planning band 3–5, expandable up to $N \le 6$ external EMs only if 1 of the first 3 qualifies) appropriate for Gate 1, or does it risk drawing premature product conclusions from an overly narrow qualitative sample?*
2. *Does permitting internal Tecblic Engineering Managers for script rehearsals introduce cultural confirmation bias, even with written non-retaliation guarantees and strict exclusion from the gate count?*
3. *In Track B, does an open, domain-agnostic discovery mandate across operational functions create a risk of superficial, scattered findings across 3–5 interviews (including split-function $N=1$ hits), or is it superior to preselecting a specific operational function (e.g., procurement)?*

### On Operating Model & Pacing (Decision 3)

4. *Does decoupling Track A from Track B create an unintended organizational bias toward building an engineering-only tool before business workflows are evaluated?*
5. *Should Track A execution proceed immediately upon authorization, or should it be held until a validated participant pipeline is established for Track B?*

### On Privacy, Safeguards & Retention (Decision 4 & Decision 5)

6. *Is six calendar months post-synthesis (subject to a 9-month hard cap from the interview date) an appropriate retention window for raw notes and mapping keys, or should raw interview records be expunged immediately upon synthesis sign-off?*
7. *Does the multi-factor re-identification risk check in Field 4 provide practical, enforceable criteria for the researcher writing synthesis summaries, or does it place an unmeasurable burden on synthesis sign-off?*
8. *Given that ORBIT lacks automated data-deletion infrastructure, is a 2-business-day operational target for participant withdrawal (covering both local disk/backup erasure and platform-level purge) realistic and operationally enforceable by a single researcher?*

---

## 8. Source Document Traceability

This brief consolidates and reconciles content from the following authoritative project artifacts:

| Document Role | Document Identifier & Path | Key Sections Cited |
| --- | --- | --- |
| **Governance Record** | [`RECORD-GATE-1-01`](file:///home/tecblic/orbit/docs/governance/gate_1_discovery_authorization_record.md)<br>`docs/governance/gate_1_discovery_authorization_record.md` | Section 4 (Operational Decision Fields 1–5), Section 5 (Prohibited Actions), Section 6 (Exit Criteria), Section 7 (Single-Founder Ratification & Review Questions), Section 8 (Gate Freeze). |
| **Track A Protocol** | [`PROTOCOL-TRACK-A-01`](file:///home/tecblic/orbit/docs/discovery/track_a_engineering_discovery_protocol.md)<br>`docs/discovery/track_a_engineering_discovery_protocol.md` | Section 1 (Proving Objective), Section 2 (Screening & External Minimum), Section 4 (Discovery Guide), Section 7 (Track A Falsification), Section 8 (Gate Freeze & Outcome Logic). |
| **Track B Protocol** | [`PROTOCOL-TRACK-B-01`](file:///home/tecblic/orbit/docs/discovery/track_b_non_engineering_discovery_protocol.md)<br>`docs/discovery/track_b_non_engineering_discovery_protocol.md` | Section 1.2 (Track Independence Invariants), Section 2 (Screening & Two Waves), Section 7 (11 Falsification Conditions), Section 8 (Gate Freeze & F1–F4 Mapping). |
| **Shared Integrity** | [`PROTOCOL-SHARED-INTEGRITY-01`](file:///home/tecblic/orbit/docs/discovery/shared_research_integrity_and_safeguards_protocol.md)<br>`docs/discovery/shared_research_integrity_and_safeguards_protocol.md` | Section 4 (Data Inventory & Storage Controls), Section 5 (Consent & 2-Day Withdrawal), Section 6 (6-Month Retention / 9-Month Hard Cap & Secure Deletion), Section 7 & 8 (Stage B/C Deferrals). |
| **Canonical Context** | [`Project_ORBIT_Canonical_Context_v43.md`](file:///home/tecblic/orbit/docs/context/Project_ORBIT_Canonical_Context_v43.md)<br>`docs/context/Project_ORBIT_Canonical_Context_v43.md` | Section B (V0 Product Direction — Two Proving Tracks over Shared Foundation, lines 8165–8210). |
| **Phase 4F Specification** | [`SPEC-PHASE-4F-02`](file:///home/tecblic/orbit/docs/specifications/phase4f_managerial_utility_proving_specification_v2.md)<br>`docs/specifications/phase4f_managerial_utility_proving_specification_v2.md` | Section 1.3 (Three-Stage Architecture), Section 2 (Pre-Conditions & S-034 Ceiling), Section 6 (Research Integrity). |

---

*BRIEF-GATE-1-OPS-DECISIONS-01: Gate 1 Operational Decisions Context Brief*
