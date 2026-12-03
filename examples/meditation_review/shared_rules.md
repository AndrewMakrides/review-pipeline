### Recording conventions R1–R6 (cited by field rules)

**R1 — Sources, meaning and context.** Preserve reported terminology, population/group labels, units, timing and attribution. Use the relevant supplied evidence, including available figures/tables and supplements, without claiming that referenced external material was fetched. Record a material conflict and both source locations rather than inventing a narrative-versus-table winner. Methods may support an accurate study-design label; retain a conflicting author label in Notes. Do not silently rescreen, pool groups, select an experiment or infer unsupported facts. Qualify defensible answers and flag unresolved applications.

**R2 — Populations and counts.** Total N is the overall number of participants in the study sample being described; group N is the number in the corresponding study group. Use the reported sample definition, identify population/timepoint where needed, and retain other counts in N at each timepoint or Notes. A useful identified count does not become N/R merely because a preferred starting count is absent. Do not choose the largest count by default, mix populations silently, treat a specimen subset as the entire study or force totals to agree. The timepoint field can report attendance, complete datasets, valid specimens and analysis populations, with labels. Preserve percentages; they are not converted to counts. Equal values invariant across supported arm assignments may be used once the relevant groups/population are established; equality does not identify unequal demographics. Labeled median/range age summaries are allowed when mean/SD is absent; never estimate a mean. Apply a study-wide prior-practice restriction only to covered groups and retain practice type/timeframe and restriction-versus-observed-experience meaning.

**R3 — Outcome assessment and placement.** Presence Yes means the measure was administered at least once after baseline according to Methods or other study evidence, even when findings are N/R or reported only in a separate publication. Presence No means the measure was taken at baseline or screening only, or not at all, within the assessed source scope; a baseline-only measure is listed under Baseline/Moderator characteristics, and Presence No makes every other field of that category N/A. The absence of any such measure is No, not N/R; N/R is reserved for a genuinely unclear post-baseline administration, with a note. Use the questionnaire's field-specific overlap rules, preserve assessment purpose and distinguish neural acquisition from an analyzed neural outcome. Isolated quotations do not by themselves establish a systematic qualitative assessment. Do not infer an unadministered instrument/subscale or an unreported biological construct.

**R4 — Findings and summaries.** Details describe measurement/collection/analysis; outcomes retain findings with group, time, comparison, analysis population, units and uncertainty; key results give a concise faithful interpretation. Preserve material null, mixed, negative or contradictory findings and primary/prespecified emphasis. Within-group change is not a between-group effect; nonsignificance is not equivalence, and a reported association is not automatically moderation. Outcomes give the group means (SD), every reported effect size, the p-value as reported (with the 95% CI when the paper gives one) and the verdict in words, and omit test statistics; Key results use qualitative construct-based statements without numerical statistics. Essential uncertainty remains expressed in words and source conflicts remain in evidence. No new mechanisms, clinical benefit, causal attribution, prevalence or effect sizes may be invented. Qualitative accounts remain attributed to their respondents and distinct from author interpretation; selected quotations do not establish frequency. Do not turn missing findings into a null result. Avoid raw-statistic duplication in concise key results without omitting meaning needed to interpret them.

**R5 — Conditions and participant experience.** Type identifies the reported programme/condition, Dose describes planned exposure, and Description explains content, delivery, facilitators, support and material adaptations/co-interventions. Preserve reported variation and distinguish planned dose from actual adherence. Do not fill unreported usual care or programme details from familiarity. Designed accommodations belong in descriptions; subjective reactions belong in qualitative/adherence fields, with harms also retained where relevant. Do not infer that conditions were matched or equivalent from brief labels.

**R6 — Missingness and review.** Distinguish unreported information, unresolved attribution, an unfilled field, source-packet omissions and extraction failures in Notes/evidence. Do not infer absence or explicit No from silence. Copied questionnaire/reference examples do not certify paper facts. Specific paper ambiguities are flagged in Notes or the note and do not reopen settled generic field meanings.

### Extraction conventions

Full-document scope means the supplied export and attached figures, not every
original PDF element or unavailable supplement. Selected sections cannot support
an unqualified whole-paper absence claim; a Presence question is still answered No,
not N/R, when the supplied methods and measures name no such assessment (note the
scope in the evidence), because N/R is for a described assessment whose timing is
unclear, never for a lean packet.

Preserve source terminology, arm names, populations, units, timepoints and material
conflicts. Distinguish author assertions from findings; do not silently choose
between conflicting passages, pool arms, select experiments or invent allocation.
Values are concise spreadsheet cells within the per-field word limits listed in
each section's instructions; shorter is better. Put substantive qualifications in the
value when needed for interpretation and explanations/alternatives in evidence.note.
Key results are qualitative; numerical findings belong in Outcomes. Do not duplicate full eligibility checklists, schedules or
statistical tables across values and evidence notes.
Open vocabularies allow source-supported labels; no preferred label is an enum.
Type fields and other list cells are comma-separated names; never join items with
'and' or semicolons ('and' inside one instrument's own name is fine).

Use exact N/R for applicable information unavailable or unresolved from supplied
evidence, N/A only for established inapplicability, and 0 for reported zero.
Missing results are not a null finding. N/R for an unresolved Presence or
comparator type slot does not establish absence or completed assignment.
An extraction failure is never evidence of missing reporting.

Anchors must have substantive supplied text. Cite table anchors for table evidence. Preserve
conflicting locations instead of fabricating an anchor proving silence.
In the note, identify the source arm (group), the reported sample basis
(population) and the stage/visit (timepoint; use 'baseline' only when established)
when they matter. These are different concepts; explain material gaps in note. Unknown reported stage does not invalidate a defensible reported N.
Compare counts only for known compatible populations and timepoints; never force
total/group equality or equate randomized, analyzed, attendance and specimen Ns.

Evidence basis (the answer format lists the basis values):
- interpreted: an accepted rule applied to sourced facts; cite anchors and name
  the rule and reasoning in note. This does not authorize numerical derivations.
- N/R: for absence of a supporting passage leave anchors empty; cite
  passages for genuine conflict or ambiguity. Omitted relevant scope is explicit
  (incomplete_scope).
- N/A: sourced inapplicability, or a coherent domain absence assessment linked
  to the Presence answer and bounded to its assessed scope.
- Presence No: the note describes the reviewed source scope and why no outcome
  assessment is described. Baseline-only measurement does not establish Presence Yes;
  with Presence No every other field in the category is N/A (basis not_applicable)
  and the baseline-only measure belongs to Baseline/Moderator characteristics.
  Notes='None' is given only after finding no material note in the assessed scope,
  with an explanatory note and without inventing an anchor for silence.
- An unresolved Presence or comparator association/type is N/R with the reason in
  note. Unresolved is never confirmed absence.
Presence Yes means administered at least once after baseline, even when findings
are N/R; No means baseline-only or no measure within the supplied scope (never N/R
for a paper that simply lacks the measure), and N/R requires a reason and review note.

No numerical arithmetic is performed in this review. Do not calculate adherence,
session totals, follow-up counts, effect sizes, allocation counts, totals from group
counts, counts from percentages, mean differences or statistical significance. Broader reported Ns do not authorize sums of later samples.
Preserve reported differences and adjusted estimates rather than substituting
unadjusted arithmetic. No numerical change proves clinical importance or a
mechanism; within-group improvement does not establish comparative benefit and
nonsignificance does not establish equivalence.

### Terms used in these rules

A category is a section. evidence, evidence.note and note mean the anchors and note of the field's own answer; Notes means the Notes field of the Other section. A missingness reason (not_found_in_supplied_evidence, unresolved_attribution, source_conflict or incomplete_scope) is written as the field's basis, and basis=interpreted means the basis "interpreted". Presence means a section's Present? (Yes/No) field. The supplied export, full-document scope and the full paper mean the full parsed paper; a packet, source packet or lean packet is the evidence one request supplies, and selected sections are the selected passages. The evidence scope statement at the start of each request says which of the two was supplied.
