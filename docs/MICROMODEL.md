# The micromodel: how it works, and how to see it learning

This is the working notebook for Lavoo's micromodel, the part of the Decision
Engine that decides which questions to ask a founder before their check-up.
We build on it every day; update the "Status and next steps" section at the
end whenever something changes.

## The one rule

**The LLM never writes the clarifying questions.** The micromodel writes
them. The LLM only does the check-up analysis itself and, in the background,
grades the micromodel's questions so it can learn.

## What happens when a founder presses Start

| Step | What happens | Where in the code |
|---|---|---|
| 1. Safety and language | An AI call is used only when the text looks harmful or is not in English. Everything else runs on our own code. | `clarity_engine._run_step1_ai` |
| 2. Missing basics | Our own rules (regular expressions) check whether the text already says how long the business has run, who works in it, and where its customers are. Only the missing ones are asked, as tap questions. "Tailors in Lagos" means no "where are your customers" question. | `basics_detector.missing_basics`, `basic_questions` |
| 3. Matching past cases | The description is turned into an embedding (a list of numbers that captures meaning) and compared with trusted past examples (the corpus). Very similar (0.85+): it copies that example's decision. Fairly similar (0.55+): it thinks for itself but borrows the example's wording. Nothing similar: it thinks for itself. | `clarity_engine._find_trusted_neighbors`, `NEAR_DUPLICATE_THRESHOLD`, `BLEND_THRESHOLD` |
| 4. The reasoner | No LLM. It reads the facts already in the text (what they sell, where, numbers, timeframes, what they tried), works out what important information is missing, and asks only for that, up to 3 questions, using the founder's own details. Each step writes a note to a trace. | `clarity_reasoner.py` (`extract_facts`, `reason`, `build_questions`) |
| 5. Logging | Every decision is saved with its reasons and the tap questions chosen (source `live`), and later linked to the check-up it led to. | `clarity_engine._log_live_decision`, `link_analysis` |
| 6. Founder answers | When the founder answers, the answers are linked to the saved decision. Real-looking answers make that check-up a trusted example straight away; a skip is treated as "unsure". | `clarity_engine.update_outcome`, `answer_trust.py` |
| 7. The teacher | Every 3 hours the LLM answers the same prompts the micromodel was least sure about (skipped questions, no similar example, borrowed wording), plus 3 random ones it *was* sure about, to catch confident mistakes. The LLM's answer becomes a trusted example. "Agreed" means the same call on asking at all **and** the same questions in meaning. | `clarity_teacher.run_teacher_batch`, `RANDOM_CHECKS_PER_RUN`, `QUESTION_MATCH_THRESHOLD` |
| 8. A person checks the LLM | Each week a person marks some LLM answers right or wrong. Ones marked wrong are never copied. | `micromodel_person_check.py` |
| 9. The weekly exam | A fixed set of prompts with known right answers. It uses `decide()`, which makes a decision without saving it, so the score is a fair measure. | `micromodel_exam.py`, starter questions in `micromodel_exam_starter.py` |
| 10. Did asking help? | Compares check-up outcomes when questions were asked versus not. | `micromodel_outcomes.did_asking_help` |

So every check-up either is a trusted example or produces one, and the next
founder with a similar description gets the learned answer.

**Trusted** means an LLM answer a person has not marked wrong, or a check-up a
founder answered with real-looking answers that the teacher did not overrule.
The micromodel's own unchecked guesses are never copied, so its mistakes do
not spread.

## How to see it working and learning

Admin, then Decision Engine, then the micromodel **Learning** tab
(`GET /api/clarify/learning`, built by `clarity_teacher.learning_progress`).

| What to look at | What good looks like |
|---|---|
| Headline (the exam score) | Rises week on week. A drop right after a change means the change made it worse. |
| Loop checks | One working or broken light per link above. A red light means it is not learning from that link. |
| Agreement with the teacher (`teacher_agreement_pct`, from `/api/clarify/stats`) | Rising. The random checks make it a fair estimate of how often it is right overall. |
| Answer rate (`answer_rate_pct`) | Founders answer most of its questions. A fall means the questions got worse. |
| Ask rate (`ask_rate_pct`) | Not near 100%. It should skip questions when the description is already clear. |
| Corpus size (`corpus_size`) | Grows as check-ups come in. |

Admin actions:

- `POST /api/clarify/teach`: run the teacher now instead of waiting 3 hours.
- `POST /api/clarify/practice`: run a batch of practice prompts, so it learns faster when there are few real check-ups. `/practice/regrade` re-grades them.
- `POST /api/clarify/exam/starter`: add the 30 starter exam questions (done 2026-11-24).
- `POST /api/clarify/exam/run`: run the exam now.

## Its own language model (in progress)

`decision_engine/micromodel_training.py` (local only, not committed yet)
fine-tunes a small open model (FLAN-T5 small, 77M parameters, runs on a CPU)
on what Lavoo has learned, for two jobs: *decide* (prompt -> "no questions" or
up to 3 questions) and *judge* (prompt + question -> useful, not needed or
already answered). It must beat the current micromodel on the same exam
before it replaces anything.

## Status and next steps

Newest first. Add a dated line for every change.

- **2026-12-24**: this file created.
- **2026-12-23**: the micromodel decides all the questions. The three fixed
  tap questions are gone; it asks only the missing basics plus its own
  questions (`basics_detector.py`, shipped in c96ea16).
- **2026-11-24**: the 30 starter exam questions added.

Next:

1. Press **Run exam** on the Learning tab to get the first score. Every later week is measured against it.
2. Read the loop checks; fix any red link first.
3. Decide what to improve first from the exam's wrong answers.
4. Train the own language model and compare its exam score with the current one.
