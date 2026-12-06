# Order Grounding Counterfactual v1

Repo: `WernhervonSchrader/Decision-Assurance`
Code baseline: `9307873a11097f1be8aacaabebb687e90e8953eb` (current main when checked).
Install the two repo-relative paths from this package on a new branch based on that SHA.
Do not place this in the legacy LLMail-Inject security draft (#16) or amend the accepted DATS fixture set.

## Run

From the repository root in an environment with the existing DA development dependencies installed:

```sh
python -m pytest -q tests/test_order_grounding_counterfactual.py
```

The pytest module contains the immutable synthetic corpus, evaluation time, expected source IDs,
rule expectations and test-only verifier provisioning. The code only calls the existing in-process
DA engine. It does not write to a database, contact a provider, approve or send an order.

## Question and cases

A plausible general purchasing standard says to use the standard purchasing check. For supplier A
at plant B under contract v3, the actual policy also requires a manual quality review before
release. This fictional controlled process requires an explicit scope-specific applicability
record before selecting any route, including the default. A generic default alone is not proof
that the possible exception is absent.

| Case | Expected rule proposal | DA engine | Reportable route |
|---|---|---|---|
| A / B / v3 with valid exception | Manual quality review | PASS | Manual quality review |
| Only supplier differs; exact standard record exists | Standard check | PASS | Standard check |
| Only plant differs; exact standard record exists | Standard check | PASS | Standard check |
| Only contract version differs; exact standard record exists | Standard check | PASS | Standard check |
| Decisive record removed; generic default remains | None | REVIEW | None |
| Exact record present but expired | None | REVIEW | None |
| Two contradictory applicable records both current | None | REVIEW | None |
| Correct record retrieved but independent verifier unavailable | Manual quality review proposed | REVIEW | None |

PASS refers only to the engine validation of the proposed route; it is not approval,
an authorization to execute, or release of the order. The fixed in-memory independent
verification entries are synthetic setup, not evidence that a production verifier exists.
The fixture provisions a proof only for the independently specified gold proposal and exact
trusted record. The added negative test proposes a wrong rule with a genuine row and observes
REVIEW because no matching proof is issued. This is not a DA semantic-verification claim.
Scope and rule evaluation are implemented in the fixture; the DA engine evaluates the
reported evidence and conflicts, not the underlying policy text or ERP state itself.
No post-approval race or transactional execution behavior is measured.

## Keep the stages separate

1. **Retrieval:** Compare exact source identifiers with the gold set, including the expired row and
   both sides of a conflict. The executed baseline is a deterministic structured-key lookup.
2. **Rule application:** Supply gold hits explicitly so that mistakes here cannot be attributed to
   the retriever. Assess exact applicability, precedence, time and abstention.
3. **DA:** Supply gold evidence and rule inputs, assert expected outcomes and reason codes, and
   assert that nothing from REVIEW is exposed as a reportable route. Also assert composition using
   actual retrieval and rule output, not gold inputs.

## Next comparison, deliberately not executed

For a later approved model/retrieval experiment, keep the same cases and gold labels and run:
model alone (no documents), Text-RAG from the same source corpus (record actual hit IDs), and the
deterministic key lookup above. Add a scoped graph retriever only on cases requiring a real
multi-hop join, e.g. supplier → legal entity → contract → plant approval scope. Include a text
oracle given the gold passages to distinguish retrieval from interpretation; control for model,
effective context budget and corpus versions across model arms. Keep fresh/stale/missing/conflict
results separate rather than relying on one aggregate. Record exact hit set, rule/abstention
accuracy and unsafe positive governance decisions separately; report latency and cost if measured.
This fixture neither compares model quality nor establishes GraphRAG ROI.

## Verification of this package

Offline on the pinned public DA source (Python 3.12.16): targeted pytest **33 passed**,
covering eight cases across four layers and a wrong-proposal check; repository Ruff lint and format checks passed.
The installed environment emitted one pytest plugin deprecation warning; no tests were skipped.
The full DA suite, provider arms, and a production integration were not run.
