# Project ORBIT — Track A Discovery Protocol & Guide
## Engineering Review Managerial Utility Discovery (Stage A / Step 1)

**Document Identifier:** `PROTOCOL-TRACK-A-01`  
**Status:** **PROPOSED PROTOCOL — PENDING FOUNDER RATIFICATION**  
**Governing Baseline:**  
- `docs/context/Project_ORBIT_Canonical_Context_v43.md` (Commit `49263d9`, Ceiling `S-034`)  
- `docs/specifications/phase4f_managerial_utility_proving_specification_v2.md` (Commit `f2bc3cd`, `SPEC-PHASE-4F-02`)  
- `docs/discovery/shared_research_integrity_and_safeguards_protocol.md` (`PROTOCOL-SHARED-INTEGRITY-01`)  
**Historical Source Material:** Refactored from `docs/pass5/phase4f_gate_a_discovery_guide.md` and `docs/pass5/phase4f_participant_invitation.md`.  
**Execution Status:** **NO PARTICIPANT OUTREACH OR DISCOVERY AUTHORIZED**  

---

## 1. Objective & Research Scope

This protocol defines the operational procedure for conducting neutral, unaided **Step-1 problem discovery conversations** with practicing Engineering Managers (EMs) and Delivery Managers (DMs).

### 1.1 Core Proving Objective
Track A investigates the managerial reality of recurring engineering operating reviews (e.g., weekly delivery syncs, sprint review prep, milestone check-ins). It tests whether:
1. Managers spend substantial manual effort reconstructing context across fragmented issue tracking (Jira) and code changes (GitHub).
2. Recurring cross-system blind spots (unmerged code marked Done, untracked merges, temporal lag) represent authentic operational pain, or are dismissed as pedantic, immaterial noise.
3. The proposed value proposition—*“Your weekly engineering operating review prepares itself”* (`S-006`)—addresses an authentic problem, or represents administrative automation without managerial utility.

### 1.2 Strict Step-1 Boundary
- This is an **unaided discovery protocol**. It is designed to learn how managers actually operate today, what information they verify, and where friction occurs.
- **Zero Solution Priming:** ORBIT’s rule catalog (`ORBIT-XB-01`, `XB-02`, `XB-03`), prototype artifacts, automated preparation features, and AI narration must **never** be mentioned or demonstrated.
- **Sample Review Artifacts Strictly Prohibited:** Public sample review artifacts (such as `phase4f_em_sample_review_engine_generated.md` or `phase4f_em_participant_brief.md`) are strictly deferred to **Stage B** and must **never** be shown or sent during Step 1.

---

## 2. Participant Screening & Cohort Composition

### 2.1 Screening Criteria (Inclusion / Exclusion)

| Dimension | Qualification Standard (Stage A Discovery) | Rationale |
| :--- | :--- | :--- |
| **Role** | Practicing Engineering Manager, Delivery Manager, or Team Lead with direct delivery accountability. | Must have active personal responsibility for running recurring delivery reviews. |
| **Team Size** | Coordinates delivery for $\ge 4$ software engineers. | Small teams (<4) typically coordinate informally; coordination overhead emerges at team scale. |
| **Review Cadence** | Conducts a recurring delivery review on a weekly, bi-weekly, or sprint-boundary cadence. | Ensures active, recurring recall of preparation workflow. |
| **Tooling Stack** | Uses Jira (Cloud or Software) alongside GitHub for active delivery tracking. | Aligns with locked cross-system direction `S-034`. |
| **Independence** | Participation is strictly voluntary; internal colleagues guaranteed zero performance evaluation impact. | Protects research integrity and prevents coerced compliance. |

### 2.2 Cohort Sizing, Stratification & Rehearsal Exclusion
- **Cohort Sizing:** Initial cohort of 3 external practicing Engineering Managers (planning band 3–5, conditionally expandable up to $N \le 6$ external EMs only if exactly 1 of the first 3 qualifies under Section 8 branching rules).
- **External Representation Minimum:** At least 3 external practicing Engineering Managers from independent growth-stage software companies (20–150 employees, matching `S-002`). Essential for cross-organizational validity.
- **Internal Script Rehearsal Role:** Internal Tecblic Engineering Managers (e.g., Warehouse Management Systems team) may participate solely to test and rehearse the interview script (`REHEARSAL-INT-xx`).
- **Strict Gate Exclusion Rule:** Internal rehearsals are for script-testing only. They do **not** count toward the external minimum of 3 (or the $N \le 6$ expanded cap), nor do they factor into the candidate advance/pause decision gate.
- **Small-Cohort Boundary:** An initial cohort of 3 (expandable to at most 6) participants provides exploratory, directional qualitative evidence. It must **not** be presented as statistically representative of the broader engineering management population.

---

## 3. Outreach Protocol & Participant Communications

### 3.1 Initial Outreach Message Template

```text
Subject: Quick question on how you prep for recurring engineering reviews

Hi [Name],

I am [Researcher Name], a software developer at [Company / Project ORBIT] researching how engineering teams run recurring delivery reviews. [One natural line on why reaching out, e.g., "I saw your recent post on engineering coordination" or "We work on adjacent engineering teams at Tecblic"].

Before building anything, I am trying to understand how engineering managers actually prepare for recurring weekly or sprint reviews, what information they verify, and where current processes create friction.

I would deeply value 30 to 45 minutes of your time to walk through one specific, recent review you ran: what you looked at, what tools you opened, and what happened afterward.

There is zero access to your systems or code, no slides or prep needed, nothing is recorded, and you can skip anything. If this process is completely smooth and not a pain point for you at all, that is genuinely useful to learn as well.

I’ve attached a short one-page overview of what to expect. Would a time next week work for a brief conversation?

Best regards,  
[Researcher Name]  
[Contact Information / Project ORBIT]
```

### 3.2 Participant One-Page Disclosure Sheet
Participants who request details must be provided the following disclosure text prior to scheduling:
- **Purpose:** Studying the real-world operational workflow of recurring engineering reviews.
- **Format:** 30–45 minute informal, semi-structured conversational walkthrough of one recent review.
- **Pseudonymisation (Not Anonymity):** Findings are de-identified under random pseudonyms (`Cohort-EM-01`, `Cohort-EM-02`). Identity keys are stored separately. Research notes are pseudonymised, not anonymous.
- **Data Safeguards:** Zero system access, zero API tokens, zero screen sharing, zero audio/video recording bots.
- **Storage & Backup:** Stored on an encrypted local workstation volume with no cloud sync; at most one encrypted offline backup permitted.
- **Retention:** Raw written notes and the mapping table are retained for six months following sign-off of the Gate 1 synthesis report, then permanently deleted.
- **Withdrawal:** Unconditional right to decline, skip questions, or withdraw. Deletion of raw notes upon withdrawal is targeted within 2 business days.
- **Synthesized Findings:** Anonymized, aggregated findings may be shared with project advisors and investors, but never with identifying participant or company details.
- **Voluntary:** Unconditional right to decline, skip questions, or end the session early without consequence.

---

## 4. Semi-Structured Discovery Interview Guide (30–45 Minutes)

The interview sequence is strictly non-leading, observational, and anchored to a **concrete, recent review cycle**.

```text
┌────────────────────────────────────────────────────────────────────────────┐
│                  TRACK A DISCOVERY INTERVIEW ARCHITECTURE                  │
├─────────┬──────────────────────────────────────────┬───────────────────────┤
│ BLOCK   │ FOCUS AREA                               │ DURATION              │
├─────────┼──────────────────────────────────────────┼───────────────────────┤
│ Block 0 │ Welcome, Consent & Ground Rules          │ 2 minutes             │
│ Block A │ Role, Team & Operating Rhythm            │ 5 minutes             │
│ Block B │ Reconstruction of the Last Review        │ 12 minutes            │
│ Block C │ Friction, Discrepancies & Verification   │ 10 minutes            │
│ Block D │ Decisions, Follow-Through & Consequences │ 8 minutes             │
│ Block E │ Existing Workarounds & Tool Satisfaction │ 5 minutes             │
│ Block F │ Neutral Close & Next Steps               │ 3 minutes             │
└─────────┴──────────────────────────────────────────┴───────────────────────┘
```

### 4.1 Block 0: Opening & Consent Confirmation (2 min)
- Confirm participant has reviewed the disclosure sheet.
- Confirm written notes only; no audio/video recording.
- Reiterate confidentiality: employer names and proprietary code must remain generic.
- State explicitly: *“We are here to learn how you actually run your reviews. If your current process is fast, easy, and painless, that is just as valuable for us to hear as hearing about frustrations.”*

### 4.2 Block A: Role, Team & Operating Rhythm (5 min)
*Objective: Establish operational context without leading.*
1. *“Tell me briefly about your team: how many engineers do you coordinate, and what is your team responsible for delivering?”*
2. *“What recurring reviews or delivery check-ins do you personally run with your team or leadership?”* (Probe: weekly sync, sprint review, milestone check-in, backlog scrub).
3. *“What is the primary purpose of that recurring review?”* (Probe: unblocking engineers, tracking commitments, updating leadership, reprioritizing).

### 4.3 Block B: Reconstruction of the Last Review (12 min)
*Objective: Anchor to real behavioral history rather than abstract opinions.*
1. *“Think back to the very last recurring review you ran. Walk me through your preparation: when did you start prepping, and what was the very first tool or screen you opened?”*
2. *“What did you look at next? What tabs or dashboards did you have open side-by-side?”*
3. *“How long did that entire preparation process take you before the meeting began?”*
4. *“Who attends the review, and what artifact or screen—if any—is displayed or shared during the meeting?”*

### 4.4 Block C: Friction, Discrepancies & Cross-System Verification (10 min)
*Objective: Discover unprompted whether cross-system mismatches exist and matter.*
1. *“While preparing for that review, did you encounter any situations where you were unsure about the real status of a work item?”*
2. *“Did you have to check multiple systems—like Jira and GitHub—to verify whether work was actually finished, or did one system give you the full truth?”*
3. *“Have you ever had a situation where a ticket showed ‘Done’ on the board, but the code hadn't actually shipped or merged? If so, how did that come to light?”* (Note: If participant says “No, that never happens”, record as negative evidence without challenging).
4. *“Have you ever seen pull requests merged without an associated ticket, or tickets closed weeks before code merged? How common is that, and does it create operational problems for you?”*
5. *“How much time during review prep do you spend actively verifying facts versus deciding what to do about them?”*

### 4.5 Block D: Decisions, Follow-Through & Consequences (8 min)
*Objective: Test whether discrepancies produce meaningful operational consequences.*
1. *“During that review meeting, what specific decisions or action items were agreed upon?”*
2. *“How were those decisions recorded, and how do you track follow-through between reviews?”*
3. *“What happens when a commitment slips or an untracked change slips into main—what are the actual consequences for your team or the business?”*
4. *“If a cross-system discrepancy slips by unnoticed, does anyone outside your team notice or care?”*

### 4.6 Block E: Existing Workarounds & Tool Satisfaction (5 min)
*Objective: Measure the adequacy and cost of current alternatives.*
1. *“What tools, automation, bots, or spreadsheets do you currently use to help assemble or run this review?”*
2. *“On a scale of completely frustrated to completely satisfied, how satisfied are you with how you prep for reviews today?”*
3. *“If you had a magic wand to fix one headache in your weekly delivery routine, what would it be?”* (Listen closely: Is it cross-system tracking, or is it Slack interruptions, shifting executive priorities, or hiring?)

### 4.7 Block F: Neutral Close (3 min)
- Thank participant for their time and candor.
- Confirm they have researcher contact details if they wish to add thoughts or request deletion.
- Do **not** offer a demo, pitch ORBIT, or ask if they would buy software.

---

## 5. Quantitative & Qualitative Effort Recording Discipline

To support the decomposed baseline effort model mandated by Spec v2 Section 9, the researcher must log the following specific effort components reported by the participant:

```text
┌────────────────────────────────────────────────────────────────────────────┐
│                     DECOMPOSED EFFORT LOGGING MATRIX                       │
├─────────────────────────────────────────────────┬──────────────────────────┤
│ Metric Parameter                                │ Participant Value Logged │
├─────────────────────────────────────────────────┼──────────────────────────┤
│ T_manual_gather (Minutes assembling status/tabs)│ [___] minutes            │
│ T_verify (Minutes cross-checking PRs/tickets)   │ [___] minutes            │
│ T_synthesize (Minutes drafting agenda/notes)    │ [___] minutes            │
│ T_baseline_total (Total review prep elapsed)    │ [___] minutes            │
│ Review Meeting Duration                         │ [___] minutes            │
│ Meeting Frequency (Weekly, Bi-weekly)           │ [___]                    │
│ Engineering Team Size                           │ [___] engineers          │
└─────────────────────────────────────────────────┴──────────────────────────┘
```

---

## 6. Qualitative Note-Taking Schema & Epistemic Logging

Immediately following the interview, the researcher must transcribe notes into a structured JSON or Markdown observation record following the dual taxonomy:

```markdown
# Session Record: [Cohort-EM-xx]
- Date: [YYYY-MM-DD]
- Organization Type: [Internal SaaS / External Growth-Stage SaaS]
- Team Size: [N] engineers
- Primary Cadence: [Weekly / Bi-weekly]
- Tools Used: [Jira Cloud / GitHub / Slack / etc.]

## Workflow Reconstruction
- Prep Process: [Chronological steps described] [PROV-REP]
- Total Prep Time: [N] minutes [PROV-REP]

## Cross-System Findings
- Status vs Reality: [Observations on ticket vs PR alignment] [PROV-REP]
- Falsification Observations: [Negative observations or statements that review is smooth] [PROV-REP]
- Blind Spot Saliency: [Did EM care about XB-01/02/03 patterns?] [PROV-REP]

## Epistemic Summary
- [CUSTOMER-VALIDATED DISCOVERY | PROV-REP]: [Observed behavior verified unprompted]
- [CUSTOMER-VALIDATED DISCOVERY | PROV-REP] (Negative Observation / Disconfirmation): [Areas where participant reported zero problem or dismissed friction]
- [RESEARCHER INFERENCE | PROV-INF]: [Analytical interpretation of participant reality]
```

### 6.1 Epistemic Taxonomy Clarification: Role of Negative Evidence
In accordance with Canonical Context v43 Section A, Project ORBIT adheres strictly to the canonical 5-level claim status taxonomy (`FACTUAL`, `CUSTOMER-VALIDATED DISCOVERY`, `HYPOTHESIS`, `RESEARCHER INFERENCE`, `ASPIRATIONAL`) paired with rigorous provenance markers (`[PROV-SRC]`, `[PROV-EXEC]`, `[PROV-SPEC]`, `[PROV-REP]`, `[PROV-INF]`).

**Negative evidence is an evidentiary observation and qualitative input**, not an independent 6th claim-status level. Negative observations (such as an EM stating that review preparation requires $<15$ minutes, that Jira-versus-GitHub status mismatches are completely harmless, or that structured review documents are unneeded) serve as primary qualitative inputs (`[PROV-REP]`). These negative observations directly inform the classification of findings under the canonical taxonomy—specifically by providing evidentiary grounds to categorize affirmative utility claims as falsified hypotheses or by establishing customer-validated findings that refute the necessity of intervention.

---

## 7. Falsification Conditions for Track A

Track A problem discovery is considered **falsified or non-viable** if:
1. **Zero Preparation Burden:** EMs report that weekly review preparation requires $<15$ minutes and creates negligible cognitive friction.
2. **Dismissal of Cross-System Discrepancies:** EMs report that mismatches between Jira status and GitHub code are either non-existent or completely harmless (e.g., *“Everyone knows code in PR is what matters; we don’t care if Jira is lagging”*).
3. **Irrelevance of Review Artifact:** EMs run conversational, ad-hoc syncs where structured review documents are rejected as bureaucratic overhead.
4. **Alternative Root Cause:** EMs state that their primary delivery friction is organizational/executive priority shifts or resource shortages, and that evidentiary review tools cannot influence their delivery outcomes.

---

## 8. Gate Freeze and Outcome Logic

### 8.1 Directional Discovery Gate Nature
This gate is explicitly designated as a **directional discovery gate**, NOT a statistically representative sample or market sizing study. The sample size ($N = 3$ to $6$ external EMs) is designed solely to establish whether the hypothesized manual reconciliation friction exists as an observable operational reality in independent organizations before committing further engineering or research resources.

### 8.2 Qualifying External Case Definition
An individual external Engineering Manager interview is classified as a **qualifying positive case** if and only if:
- The participant describes a **specific, recent review-cycle instance** (anchored to an actual past meeting, not a hypothetical scenario) that involved **$\ge 1$ hour of manual reconciliation** across **$\ge 2$ distinct tools or data sources** (e.g., cross-referencing Jira tickets against GitHub pull requests, CI/CD pipelines, or Slack channels).

If the participant reports that review prep takes $<1$ hour, relies on a single source of truth, or involves no cross-system manual checking, the interview is classified as a non-qualifying case (negative evidence).

### 8.3 Initial Sample & Branching Logic ($N = 3$ External EMs)
The first wave of discovery evaluates exactly three ($3$) completed interviews with practicing external Engineering Managers (excluding internal rehearsals):
1. **$\ge 2$ of the first 3 qualify ($\ge 67\%$):**
   - **Outcome:** **ADVANCE CANDIDATE**.
   - The Track A problem hypothesis is directionally supported. Track A advances to Stage B preparation (sample review artifact validation), subject to final synthesis sign-off.
2. **0 of the first 3 qualify (0%):**
   - **Outcome:** **PAUSE AND REVISIT THE WEDGE**.
   - The initial wedge is not validated. Discovery on the engineering review preparation thesis halts, triggering an executive review to evaluate whether to pivot, redesign the entry point, or terminate Track A.
3. **Exactly 1 of the first 3 qualifies (33%):**
   - **Outcome:** **EXPAND SAMPLE**.
   - The evidence is ambiguous. The researcher is authorized to interview **up to 3 additional external Engineering Managers** (expanding the external cohort to a total of up to $N = 6$ external EMs).

### 8.4 Expanded Cohort Closure Rule (Total $N \le 6$ External EMs)
If the sample is expanded to resolve ambiguity:
- **$\ge 2$ of the total expanded cohort qualify:**
  - **Outcome:** **ADVANCE CANDIDATE**.
  - The threshold of two independent validating external cases is achieved. Track A advances.
- **$< 2$ of the total expanded cohort qualify (i.e., only 1 of 4, 5, or 6 qualifies):**
  - **Outcome:** **PAUSE AND REVISIT THE WEDGE**.
  - A single positive case out of up to 6 interviews constitutes an isolated exception rather than a recurring operational pattern. Track A is paused.

### 8.5 Pre-Result Gate Freeze
To prevent post-hoc rationalization, cherry-picking, or moving the goalposts based on preliminary interview impressions:
- These gate criteria, thresholds, and branching rules must be **formally frozen and committed to version control prior to initiating any participant outreach**.
- Once outreach begins, the gate logic cannot be modified without a formal change control record approved through the founder governance process.

### 8.6 Negative Evidence Preservation
Regardless of whether Track A achieves ADVANCE CANDIDATE or PAUSE:
- All negative observations, disconfirming statements, and non-qualifying interviews **must be fully documented and preserved in the final Gate 1 synthesis report**.
- Advancing the gate does not erase or suppress negative findings; identified points of friction, indifference, or alternative workflows must directly inform subsequent product and specification iterations.

---

*PROTOCOL-TRACK-A-01: Track A Engineering Review Managerial Utility Discovery Protocol*
