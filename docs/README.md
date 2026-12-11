# niome documentation

| doc | read it for |
|---|---|
| [benchmark.md](benchmark.md) | how both task components build and score tasks (`sv`: windows, SV planting, reads, decoy candidates, truvari-equivalent matching; `rd`: patients, stress windows, planting into real reads, QC, per-patient scoring); the bootstrap; `scripts/benchmark.py` |
| [model.md](model.md) | the `.dvw` format, the pinned DeepVariant base, the model hash, validation rules, copy control |
| [training.md](training.md) | `scripts/finetune_dv.py`: training examples, the frozen-backbone fine-tune, where the headroom is |
| [validation.md](validation.md) | commitment → envelope → intake statuses → DeepVariant evaluation; epochs, task source, decision, weights; every `EpochSpec`, `DVSpec`, parameter |
| [miner.md](miner.md) | step by step: export base, train, pack, validate, eval, seal, host, submit |
| [validator.md](validator.md) | running a validator: requirements, flags, directories, key publishing, dev mode |
| [scoring.md](scoring.md) | a short reference for the scorer |
| [tools.md](tools.md) | **every CLI, script and in-image helper with all flags; minimap2 2.28 install and pin; DeepVariant rootfs; environment variables** |
| [design.md](design.md) | design rationale, trust model, known limitations |
| [glossary.md](glossary.md) | every term, abbreviation and status code, grouped by area |

## Pipeline at a glance

```mermaid
flowchart LR
  C[channel 0: svs6 commitment + fee payment] --> E[envelope fetch + decrypt] --> V[.dvw validation + copy checks]
  S[seed block hash] --> T[task component build: rd patients or sv windows]
  T --> ME[make_examples once per sample, in the task's call mode]
  V --> CV[call_variants per model: base, king, challengers]
  ME --> CV --> PP[VCF per sample]
  PP --> SC[component evaluate -> counts per unit -> composite]
  SC --> K{king of the hill: margin + paired bootstrap over units}
  K --> W[owner sets weights by hotkey; followers copy them]
  K --> PUB[public: submissions list, leaderboard, king .npz only]
```

## Five-minute tour

```bash
python3 scripts/build_resources.py
python3 scripts/deepvariant/pull_image.py /opt/dv-root 1.10.0
python3 -m pytest -q                                              # unit tests, no DeepVariant needed
python3 scripts/finetune_dv.py examples && python3 scripts/finetune_dv.py train && python3 scripts/finetune_dv.py pack
python3 scripts/benchmark.py work/dv_ref/model.dvw --tasks 4
python3 scripts/run_local_epoch.py --fresh                        # two epochs, real DeepVariant
```
