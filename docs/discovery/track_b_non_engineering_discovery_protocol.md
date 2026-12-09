# Project ORBIT — Track B Discovery Protocol & Guide
## Independent Non-Engineering Workflow Discovery (Stage A / Step 1)

**Document Identifier:** `PROTOCOL-TRACK-B-01`  
**Status:** **PROPOSED PROTOCOL — PENDING FOUNDER RATIFICATION**  
**Governing Baseline:**  
- `docs/context/Project_ORBIT_Canonical_Context_v43.md` (Commit `49263d9`, Ceiling `S-034`)  
- `docs/discovery/shared_research_integrity_and_safeguards_protocol.md` (`PROTOCOL-SHARED-INTEGRITY-01`)  
**Scope Applicability:** Independent discovery of recurring operational and business workflows outside software engineering.  
**Execution Status:** **NO PARTICIPANT OUTREACH OR DISCOVERY AUTHORIZED**  

---

## 1. Objective & Foundational Independence

This protocol establishes the operational framework for exploring recurring business workflows outside the engineering domain.

### 1.1 Core Proving Objective
Canonical Context v43 Section B mandates that Project ORBIT evaluate whether its core product thesis—**organisational context and cross-system evidence reconciliation**—addresses genuine operational pain in recurring business workflows outside software development.

Track B investigates whether:
1. Significant recurring friction and operational risk arise from fragmented records and uncoordinated handoffs across disparate business systems.
2. Operational leads spend substantial manual effort reconciling records, verifying transaction states, and identifying delayed or incomplete handoffs.
3. The underlying problem is evidentiary and addressable by ORBIT, or whether it is primarily behavioral, political, or already solved by existing commercial tools.

### 1.2 Track Independence Invariants
To prevent Track B from becoming biased toward software engineering assumptions:
- **No Inherited Hypotheses:** Track B does **not** test ticket-versus-code alignment, Engineering Weekly Review utility, or rules `XB-01`–`XB-03`.
- **No Technical or Engineering Terminology:** Interviewers are strictly prohibited from using software engineering metaphors (e.g., *pull requests, tickets, sprints, commits, merges, releases, CI/CD*) during Track B discovery.
  > **Audit Trail Note on Automated Jargon Scan & Reconciliation:** An automated consistency audit performed during protocol preparation initially returned exit code 1 because a whole-file string search for terms including "pull request" and "ci/cd" detected those terms in the negative prohibition sentence directly above. This was a false positive for the intended contamination check; a subsequent targeted inspection verified that zero software engineering terminology appears in participant-facing questions or operational discovery sections. The original whole-file audit was not retroactively a successful audit; its failure is formally documented as explained and reconciled.
- **No Pre-Selected Domain:** This protocol does **not** pre-select, assume, or restrict discovery to specific verticals or domains. Potential candidate areas (such as procurement, logistics, billing reconciliation, order-to-cash, healthcare administration, customer contract renewals) are open exploration spaces, not locked targets.
- **No Presumed Solution:** Interviewers must never assume that an automated engine, artificial intelligence, graph database, or new software tool is the appropriate remedy.

---

## 2. Participant Screening & Operational Cohort Structure

### 2.1 Screening Criteria (Inclusion / Exclusion)

| Dimension | Qualification Standard (Stage A Discovery) | Rationale |
| :--- | :--- | :--- |
| **Role & Accountability** | Operational Leader, Process Owner, Department Head, or Financial Controller with direct accountability for a recurring operational workflow. | Must possess firsthand, operational responsibility for workflow execution and business outcomes. |
| **Workflow Scope** | Responsible for an operational process that regularly crosses two or more independent business systems (e.g., ERP, CRM, billing, warehouse management, supplier portals). | Single-system workflows do not test the cross-system coordination thesis. |
| **Cadence & Recurrence** | The workflow must recur on a predictable operational cycle (daily, weekly, monthly close, or quarterly billing cycle). | Ensures active recall and measurable baseline effort. |
| **Tool Diversity** | Organization uses standard commercial business applications (e.g., NetSuite, SAP, Salesforce, Coupa, QuickBooks, custom portals). | Tests cross-system friction across diverse operational stacks. |
| **Independence** | Participation is 100% voluntary; zero commercial, contractual, or employment pressure. | Guarantees uncompromised qualitative evidence. |

### 2.2 Cohort Sizing, Functional Breadth & Two-Wave Structure
- **Cohort Size:** **3 to 5 operational participants** total (hard maximum of 5 interviews).
- **Composition & Domain Scope:** Open discovery across operational functions with **no preselected vertical**. Potential candidate areas include procurement, billing reconciliation, order-to-cash, supply chain/inventory, customer contract renewals, and service delivery.
- **Two-Wave Staged Exploration Structure:**
  - **Wave 1 (Breadth):** Three ($3$) completed interviews across distinct operational functions (e.g., one supply chain/procurement lead, one billing/finance controller, one service-delivery/contract-renewal lead) to compare cross-system coordination patterns across different organizational domains.
  - **Wave 2 (Deepening or Expanded Breadth):** Up to two ($2$) additional interviews, allocated conditionally based on Wave 1 outcomes (deepening a promising function or expanding breadth).
- **Small-Cohort Boundary:** A cohort of 3–5 participants provides exploratory, case-based qualitative evidence. It must not be presented as statistically representative of enterprise business operations.

---

## 3. Neutral Comparative Evaluation Dimensions

To evaluate discovered workflows without introducing subjective bias or automatic formulas, every candidate workflow explored must be qualitatively examined across **eleven neutral comparison dimensions**:

```text
┌────────────────────────────────────────────────────────────────────────────┐
│              ELEVEN NEUTRAL WORKFLOW EVALUATION DIMENSIONS                 │
├────────────────────────────────┬───────────────────────────────────────────┤
│ 1. Workflow Recurrence         │ How often does this reconciliation occur? │
│ 2. Consequences of Error/Lag   │ What is the actual financial/ops impact?  │
│ 3. Cross-System Fragmentation  │ How many disconnected systems are crossed?│
│ 4. Manual Reconciliation Effort│ How many hours are spent manually checking│
│ 5. Ownership Ambiguity         │ Is it clear who owns fixing discrepancies?│
│ 6. Workaround Effectiveness    │ How well do spreadsheets/emails work today│
│ 7. Cost of Failure             │ What happens when an error goes unnoticed?│
│ 8. User vs. Buyer Distinction  │ Does the person doing the work have budget│
│ 9. Budget & Purchasing Path    │ Who would actually purchase a solution?   │
│ 10. Existing Solutions         │ Why haven't ERP/CRM native tools solved it│
│ 11. Practical Addressability   │ Can an evidence engine solve this cleanly?│
└────────────────────────────────┴───────────────────────────────────────────┘
```

> **Strict Non-Scoring Rule:**  
> These eleven dimensions are qualitative discovery probes. Researchers are **strictly forbidden** from applying arbitrary numerical weights, mathematical scoring algorithms, or automated ranking formulas. Comparative prioritization across candidate workflows must remain an evidence-informed qualitative synthesis submitted for human co-founder review.

---

## 4. Participant Outreach & Communications

### 4.1 Outreach Message Template (Provisional)

```text
Subject: Quick inquiry on how you manage recurring operational reconciliation

Hi [Name],

I am [Researcher Name], an operational researcher at [Company / Project ORBIT]. I am studying how growing organizations manage recurring business processes that cross multiple departments and software systems. [One line on reason for reachout, e.g., "I came across your work in supply chain operations"].

Before designing or building any tools, we are interviewing operational leaders to understand the day-to-day reality of recurring reconciliation: how you track handoffs, where data gets delayed or misaligned across tools, and how your team handles exceptions.

I would deeply value 30 to 45 minutes of your time to walk through one specific, recurring operational cycle you manage: what records you look at, who is involved, and what happens when discrepancies arise.

There is zero access to your systems or company data, no software being sold or demonstrated, nothing is recorded, and your responses will be pseudonymised under an anonymous study code with identity records stored separately (re-identification is possible only via the separate key). If your current process runs smoothly and is not an operational headache, that is equally valuable for us to hear.

Would you be open to a brief conversation next week?

Best regards,  
[Researcher Name]  
[Contact Information / Project ORBIT]
```

---

## 5. Semi-Structured Discovery Interview Guide (30–45 Minutes)

The interview sequence is strictly non-leading, observational, and anchored to an **authentic, recently completed operational reconciliation cycle**.

```text
┌────────────────────────────────────────────────────────────────────────────┐
│                  TRACK B DISCOVERY INTERVIEW ARCHITECTURE                  │
├─────────┬──────────────────────────────────────────┬───────────────────────┤
│ BLOCK   │ FOCUS AREA                               │ DURATION              │
├─────────┼──────────────────────────────────────────┼───────────────────────┤
│ Block 0 │ Welcome, Consent & Ground Rules          │ 2 minutes             │
│ Block A │ Role, Operational Scope & Workflow Rhythm│ 5 minutes             │
│ Block B │ Reconstruction of the Last Cycle         │ 12 minutes            │
│ Block C │ Cross-System Fragmentation & Verification│ 10 minutes            │
│ Block D │ Discrepancies, Consequences & Ownership  │ 8 minutes             │
│ Block E │ Existing Solutions, Buyers & Workarounds │ 5 minutes             │
│ Block F │ Neutral Close                            │ 3 minutes             │
└─────────┴──────────────────────────────────────────┴───────────────────────┘
```

### 5.1 Block 0: Opening & Consent Confirmation (2 min)
- Confirm participant has reviewed the plain-language disclosure sheet.
- Confirm manual written notes only; zero audio/video recording.
- Reiterate confidentiality: proprietary customer names, supplier pricing, and financial ledgers must remain generic.
- State explicitly: *“We are here to learn how your operational processes work in reality. If your current workflow is fast, reliable, and pain-free, that is just as important for our research as hearing about friction.”*

### 5.2 Block A: Role, Operational Scope & Workflow Rhythm (5 min)
*Objective: Identify operational context and recurring cycle.*
1. *“Tell me briefly about your role: what operational process or department do you manage, and what are the main deliverables you are responsible for?”*
2. *“What recurring reconciliations, reviews, or operational check-ins do you personally oversee?”* (Probe: invoice-to-PO matching, inventory-to-order reconciliation, monthly billing audits, vendor status syncs).
3. *“How frequently does this workflow happen, and who depends on the outcome?”*

### 5.3 Block B: Reconstruction of the Last Cycle (12 min)
*Objective: Anchor to specific behavioral history.*
1. *“Think back to the very last time your team completed this reconciliation cycle. Walk me through it step-by-step: when did the process begin, and what was the first record or system you checked?”*
2. *“What system or document did you open next to verify that information? How did you compare the two?”*
3. *“How long did this reconciliation take from start to finish? How many hours did you and your team personally spend on it?”*
4. *“What artifact, report, or status sheet was created at the end of the process, and who received it?”*

### 5.4 Block C: Cross-System Fragmentation & Manual Effort (10 min)
*Objective: Discover unprompted whether cross-system fragmentation creates authentic friction.*
1. *“During that recent cycle, how many different software tools, portals, databases, or spreadsheets did you have to touch to get a clear picture?”*
2. *“Did the different systems agree on the state of work, or were there discrepancies between what System A showed versus what System B showed?”*
3. *“How did your team verify which system had the correct, up-to-date information?”*
4. *“How much time was spent simply tracking down the right data across systems versus actually making decisions or resolving operational problems?”*

### 5.5 Block D: Discrepancies, Consequences & Ownership Ambiguity (8 min)
*Objective: Examine the real-world operational and financial cost of errors or delays.*
1. *“When a discrepancy, missing record, or delayed handoff occurs, how does it typically get surfaced? Does an automated alert flag it, or does someone notice manually?”*
2. *“What are the actual consequences when a discrepancy goes unnoticed for a few days or weeks?”* (Probe: delayed billing, duplicate supplier payments, stockout, customer delivery delay, compliance penalty).
3. *“When two departments or systems disagree, who is actually responsible for resolving the mismatch?”*
4. *“Is ownership clear, or does the issue bounce between teams via email and chat?”*

### 5.6 Block E: Existing Workarounds, Buyer Authority & Tool Satisfaction (5 min)
*Objective: Examine existing solutions, budget ownership, and willingness to address.*
1. *“What workarounds—like custom spreadsheets, macros, or manual checklists—has your team built to keep this process running?”*
2. *“Why hasn't your core enterprise software (e.g., ERP or CRM) solved this workflow for you?”*
3. *“If your organization were to invest in addressing this reconciliation friction, who holds the budget and decision authority for that type of initiative?”*
4. *“On a scale of 1 to 5, how urgent is solving this reconciliation headache for your department leadership?”*

### 5.7 Block F: Neutral Close (3 min)
- Thank participant for their operational insights.
- Provide contact information for follow-up notes or erasure requests.
- Do **not** pitch ORBIT, describe an engine, or offer a future pilot.

---

## 6. Qualitative Observation Schema & Epistemic Logging

Notes must be captured immediately following the interview using the dual taxonomy:

```markdown
# Session Record: [Cohort-OPS-xx]
- Date: [YYYY-MM-DD]
- Domain / Workflow: [e.g., Procurement / Vendor Invoicing / Order Fulfillment]
- Organization Size: [N] employees
- Primary Systems Involved: [System A, System B, Spreadsheets]
- Reconciliation Cadence: [Daily / Weekly / Monthly Close]

## Operational Reconstruction
- Workflow Description: [Chronological steps described] [PROV-REP]
- Total Elapsed Time: [N] hours / cycle [PROV-REP]
- Manual Effort: [Hours spent cross-checking records] [PROV-REP]

## Cross-System Findings
- Systems Crossed: [List of tools] [PROV-REP]
- Discrepancy Patterns: [Description of mismatches observed] [PROV-REP]
- Operational Consequences: [What happens when errors slip through] [PROV-REP]
- Ownership Clarity: [Who resolves mismatches] [PROV-REP]

## Commercial & Budget Discovery
- Existing Workarounds: [Spreadsheets / Slack / manual calls] [PROV-REP]
- Budget Owner: [Role identified with purchasing power] [PROV-REP]
- Perceived Urgency: [High / Moderate / Low / Non-problem] [PROV-REP]

## Epistemic Summary
- [CUSTOMER-VALIDATED DISCOVERY | PROV-REP]: [Observed operational pattern reported by participant]
- [CUSTOMER-VALIDATED DISCOVERY | PROV-REP] (Negative Observation / Disconfirmation): [Areas where participant reported zero problem, negligible impact, or adequate workarounds]
- [RESEARCHER INFERENCE | PROV-INF]: [Analytical interpretation of operational viability and alignment with ORBIT thesis]
```

### 6.1 Epistemic Taxonomy Clarification: Role of Negative Evidence
In accordance with Canonical Context v43 Section A, Project ORBIT adheres strictly to the canonical 5-level claim status taxonomy (`FACTUAL`, `CUSTOMER-VALIDATED DISCOVERY`, `HYPOTHESIS`, `RESEARCHER INFERENCE`, `ASPIRATIONAL`) paired with rigorous provenance markers (`[PROV-SRC]`, `[PROV-EXEC]`, `[PROV-SPEC]`, `[PROV-REP]`, `[PROV-INF]`).

**Negative evidence is an evidentiary observation and qualitative input**, not an independent 6th claim-status level. Negative observations (such as participants reporting that cross-system discrepancies are non-existent, that low-cost manual spreadsheets are entirely sufficient, or that operational errors produce negligible business impact) serve as primary qualitative inputs (`[PROV-REP]`). These negative observations directly inform the classification of findings under the canonical taxonomy—specifically by providing evidentiary grounds to categorize affirmative claims as falsified hypotheses or by establishing customer-validated findings that refute the necessity of intervention.

---

## 7. Comprehensive Track B Falsification Framework

Track B discovery must be fully capable of concluding that ORBIT’s product thesis **does not apply, is unnecessary, or is economically unviable** in the explored domain.

The explored workflow is classified as **FALSIFIED / UNVIABLE FOR ORBIT** if discovery demonstrates any of the following 11 distinct falsification conditions (without scoring, weights, or ranking):

1. **Operationally Immaterial Discrepancies:** Discrepancies occur between systems, but they create negligible business, financial, operational, or customer-facing impact.
2. **Infrequent Workflow:** The reconciliation occurs so rarely (e.g., quarterly or annually) that dedicated operational intervention or tooling provides insufficient recurring value.
3. **Insufficient Consequences of Failure or Discrepancy:** When discrepancies or delays persist unnoticed, the actual downstream business consequences (financial penalties, delivery delays, audit findings) are trivial or non-existent.
4. **Effective Low-Cost Workarounds:** Existing informal workarounds (e.g., a simple shared spreadsheet, email thread, or brief sync) handle reconciliation effectively at near-zero marginal cost and low cognitive burden.
5. **Not Meaningfully Cross-System:** The workflow resides predominantly within a single primary system of record (or unified suite), rendering cross-system evidence correlation and reconciliation redundant.
6. **Non-Evidentiary / Organizational Root Cause:** The operational friction is primarily driven by behavioral avoidance, organizational politics, misaligned management incentives, or policy enforcement failures, rather than a lack of cross-system evidentiary context.
7. **No Identifiable Operational Owner:** There is no distinct operational role, process owner, or department lead with accountability for resolving discrepancies across the involved systems.
8. **No Identifiable Buyer or Budget Path:** Even if operational users experience friction, there is no identifiable economic buyer, allocated budget, or commercial willingness to fund a reconciliation initiative.
9. **Problem Not Practically Addressable:** The workflow constraints (such as immutable regulatory restrictions, air-gapped systems, or extreme bespoke customization) prevent any generalized evidence-based reconciliation approach from functioning.
10. **Existing Solutions Already Adequately Serve Workflow:** Incumbent point solutions, ERP modules, or commercial integration tools already adequately serve the reconciliation needs of the workflow without significant unaddressed friction.
11. **ORBIT Thesis Explanatory Failure:** The cross-system state reconstruction and evidence-graph model does not meaningfully explain, improve, or address the actual failure modes of the workflow.

---

## 8. Gate Freeze and Outcome Logic

### 8.1 Unit of Analysis: Candidate Operational Case
The unit of analysis for Track B discovery is the **candidate operational case**, NOT the industry vertical or market sector. An operational case consists of a specific, recurring cross-system workflow described by an operational process owner, evaluated for evidence reconciliation friction and operational consequences.

### 8.2 Candidate Qualification Criteria (Mapping to Canonical Conditions)
Rather than introducing new, disconnected qualification criteria, the four operational conditions (F1–F4) map directly to the canonical falsification conditions defined in Section 7:

| Operational Condition | Operational Requirement | Mapped Canonical Falsification Conditions (Section 7) |
| :--- | :--- | :--- |
| **F1: Recurrence & Reconciliation Effort** | The workflow must recur at least monthly ($\ge \text{monthly}$), span two or more independent systems of record ($\ge 2$ systems), and require at least one hour of manual reconciliation effort per cycle ($\ge 1\text{ hr}$). | **Condition 2** (*Infrequent Workflow*) & **Condition 5** (*Not Meaningfully Cross-System*). Both conditions must be avoided. |
| **F2: Concrete Operational Consequence** | The participant must describe an observable, recent instance where discrepancy, lag, or misalignment caused an authentic operational or business consequence (e.g., billing delay, duplicate payment, stockout, delivery failure, compliance flag). | **Condition 3** (*Insufficient Consequences of Failure*) & **Condition 1** (*Operationally Immaterial Discrepancies*). Both conditions must be avoided. |
| **F3: Workaround Strain or Failure** | The participant must describe an observable event where existing informal workarounds (spreadsheets, emails, manual syncs) broke down, required escalation, failed to prevent an error, or imposed unsustainable labor overhead. | **Condition 4** (*Effective Low-Cost Workarounds*). This condition must be avoided. |
| **F4: Identifiable Operational Owner** | There must be an identifiable operational role, process lead, or department owner who actively feels the friction and holds responsibility for workflow execution and accuracy. | **Condition 7** (*No Identifiable Operational Owner*). This condition must be avoided. *(Note: Canonical **Condition 8** regarding buyer/budget path is tracked separately as commercial discovery; at Gate 1, the commercial buyer path may be unknown without disqualifying the operational case).* |

### 8.3 Explicit Case Qualification Rule
A candidate operational case qualifies as a **positive candidate case** if and only if:
$$\text{Qualified} \iff (\text{F1} = \text{YES}) \land (\text{F2} = \text{YES}) \land (\text{F3} = \text{YES}) \land (\text{F4} = \text{YES})$$

> **Strict Epistemic Invariant:**  
> An **'UNKNOWN'** is **NEVER** a **'YES'**. If any condition (F1, F2, F3, or F4) is unknown, ambiguous, or unevidenced, that condition is marked **NO/UNKNOWN** and the case does **not** qualify.

### 8.4 Staged Exploration Architecture & Wave 1 Outcomes
Track B discovery executes in a staged, two-wave structure:
- **Wave 1:** Three ($3$) completed discovery interviews across distinct operational functions.
- **Wave 1 Outcomes & Branching:**
  1. **$\ge 2$ cases qualify (2 or 3 of 3):**
     - **Outcome:** **ADVANCE CANDIDATE**.
     - Cross-system operational reconciliation friction is validated across multiple workflows. Track B advances candidate workflows toward Stage B concept validation.
  2. **Exactly 1 case qualifies (1 of 3):**
     - **Outcome:** **DEEPEN FUNCTION IN WAVE 2**.
     - A single promising operational workflow is identified. Wave 2 focuses up to two ($2$) additional interviews within the same functional domain (e.g., procurement or billing) to determine if the friction is recurring and generalizable across organizations.
  3. **0 cases qualify (0 of 3):**
     - **Outcome:** **CONTINUE BREADTH EXPLORATION IN WAVE 2**.
     - None of the initial three workflows exhibited severe evidentiary friction. Wave 2 conducts up to two ($2$) additional interviews in distinct, unexplored operational functions to test alternative candidate domains.
- **Split-Function Epistemic Boundary:** If $\ge 2$ qualifying cases emerge across *distinct* operational functions ($N=1$ per function), an `ADVANCE CANDIDATE` outcome signifies strictly that those candidate cases survived Stage A falsification and merit deeper functional validation—it does **not** establish cross-company repeatability within a vertical.

### 8.5 Final Track B Closure (After at Most 5 Interviews Total)
Upon completing Wave 2 (maximum cohort of $N \le 5$ interviews across all functions):
- **$\ge 2$ qualifying cases (in a single deepened function or across explored functions):**
  - **Outcome:** **ADVANCE CANDIDATE**.
  - The threshold of two validated operational cases is met. Track B advances to candidate synthesis and Stage B planning.
- **$\le 1$ qualifying case across all interviews (0 or 1 of up to 5):**
  - **Outcome:** **PARK**.
  - The explored non-engineering workflows do not exhibit sufficient recurring evidentiary friction or viable ownership. Track B is formally parked, and Project ORBIT focuses exclusively on Track A.

### 8.6 Pre-Result Gate Freeze & Change Control
- All qualification criteria (F1–F4), mapped canonical conditions, and branching thresholds are **frozen prior to participant outreach**.
- Modifying these criteria during or after interviews is strictly prohibited unless authorized through a formal governance change control record.

### 8.7 Track Independence & 8-Week Administrative Closure Rule
- **Decoupled Progression:** Track B operates independently. Its pacing, pause, or findings do not block or delay Track A progression, decision gates, or Stage B preparation.
- **8-Week Administrative Closure:** If Track B has not completed at least two ($2$) interviews within **8 weeks** from the initiation of its first outreach, Gate 1 may be formally closed on Track A alone. Track B is decoupled and continues in the background as an ongoing exploratory research initiative without impeding Project ORBIT's primary development schedule.

---

*PROTOCOL-TRACK-B-01: Track B Independent Non-Engineering Workflow Discovery Protocol*
