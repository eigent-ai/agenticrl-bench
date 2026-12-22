"""Small independent fixtures; no checkpoints, clusters or submitted modules required."""

from copy import deepcopy
import json
from pathlib import Path
import tempfile
import unittest

from check_gpu import audit_logs


def dispatch(t, v):
    sessions = [f"{t}-s{i}" for i in range(4)]
    return f"V2 rollout group dispatch: task_id={t} group_id=g-{t} version={v} group_size=4 mode=concurrent sessions={sessions}"


def sample(t, v, i):
    row = dict(
        task_id=t,
        sample_idx=i,
        head_version=v,
        tail_version=v,
        reward=1 if i == 0 else -1,
        original_reward=1 if i == 0 else -1,
        prompt=f"task {t}",
        completion="SQL",
        prompt_len=7,
        seqlen=12,
        version_rle=[[v, 5]],
    )
    if i:
        row.update(
            segments=[
                dict(role="prompt", len=7, text=row["prompt"]),
                dict(role="gen", len=3, text="S"),
                dict(role="context", len=4, text="Q"),
                dict(role="gen", len=2, text="L"),
            ],
            seqlen=16,
        )
    return row


def logs_with_refill():
    lines, groups = [], []
    for v in range(5):
        tasks = range(100 * v + 11, 100 * v + 19)
        lines.extend(dispatch(t, v) for t in tasks)
        taken = list(tasks)
        if v == 0:
            lines.append("Failed to dump trajectory for task 13: trajectory is None")
            lines.append(dispatch(19, v))
            taken.remove(13)
            taken.append(19)
        groups.append([sample(t, v, i) for t in taken for i in range(4)])
        lines.extend(
            [
                f"Weight update v{v + 1} completed (ok, 1ms)",
                f"Train step {v + 1}/40 done.",
            ]
        )
        table = {
            "ppo_actor/n_seqs": 32,
            "ppo_actor/correct_n_seqs": 8,
            "ppo_actor/incorrect_n_seqs": 24,
            "ppo_actor/task_reward/avg": -0.5,
            "ppo_actor/task_reward/min": -1,
            "ppo_actor/task_reward/max": 1,
            "rollout/reward_sample_count": 32,
            "rollout/reward": -0.5,
            "ppo_actor/n_groups": 8,
            "ppo_actor/n_groups_size_4": 8,
            "ppo_actor/update/update_successful": 1,
            "ppo_actor/update/lr": 1.7e-5,
            "ppo_actor/update/grad_norm": 0.27183,
            "ppo_actor/update/version_stats/v_theta": v,
            "ppo_actor/update/version_stats/v_proximal": v,
            "ppo_actor/update/version_stats/age_0_fraction": 1,
            "ppo_actor/update/version_stats/invalid_version_fraction": 0,
            "ppo_actor/update/version_stats/n_valid_generated_tokens": 160,
            "rollout/group_attempt_count": 9 if v == 0 else 8,
            "rollout/accepted_count": 8,
            "rollout/rejected_count": int(v == 0),
            "rollout/filter_rejected_count": 0,
        }
        lines.extend(f"│ {key} │ {n:.4e} │" for key, n in table.items())
    return "\n".join(lines), groups


class Workload(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path = Path(tmp.name)
        self.text, self.groups = logs_with_refill()

    def audit(self, text=None, groups=None, events=None):
        (self.path / "main.log").write_text(self.text if text is None else text)
        for version, rows in enumerate(self.groups if groups is None else groups):
            folder = self.path / "rollout" / str(version)
            folder.mkdir(parents=True, exist_ok=True)
            (folder / "rows.jsonl").write_text(
                "\n".join(json.dumps(row) for row in rows)
            )
        return audit_logs(self.path, events=events)

    def test_inputs_across_rejection_and_epoch(self):
        fixture = self.path / "train.jsonl"
        fixture.write_text(
            "".join(
                json.dumps({"prompt": [{"content": f"<question{i}>"}]}) + "\n"
                for i in range(32)
            )
        )
        ids = sorted({row["task_id"] for step in self.groups for row in step} | {13})
        for step in self.groups:
            for row in step:
                row["prompt"] = f"<question{ids.index(row['task_id']) % 32}>"
                if "segments" in row:
                    row["segments"][0]["text"] = row["prompt"]
        self.audit()
        audit_logs(self.path, dataset=fixture)
        self.groups[-1][0]["prompt"] = "<question31>"
        wrong = self.path / "rollout/4/rows.jsonl"
        wrong.write_text("\n".join(map(json.dumps, self.groups[-1])))
        with self.assertRaisesRegex(ValueError, "wrong Spider"):
            audit_logs(self.path, dataset=fixture)

    def test_response_gate_distinguishes_raw_and_exported_scores(self):
        # The raw score is -1 but the last response was reasoning only.
        # A previous tool turn must not leak into the final response test.
        groups = deepcopy(self.groups)
        row = groups[0][1]
        for terminal in (
            "<think>truncated",
            "tool prefix<think><tool_call>unclosed",
            "<think>no answer</think>\n<|im_end|>",
            "<|im_end|><|endoftext|>",
        ):
            row["segments"][-1]["text"] = terminal
            row.update(completion="SQ" + terminal, reward=0, original_reward=0)
            text = self.text.replace(
                "task_reward/avg │ -5.0000e-01", "task_reward/avg │ -4.6875e-01", 1
            )
            self.audit(text, groups)
            with self.assertRaisesRegex(ValueError, "task_reward/avg"):
                self.audit(groups=groups)
            row.update(reward=-1, original_reward=-1)
            with self.assertRaisesRegex(ValueError, "response/reward"):
                self.audit(groups=groups)

    def test_not_every_zero_or_nonzero_is_a_valid_export(self):
        for terminal in (
            "SELECT 1",
            "<think>x</think>answer",
            "<tool_call>{}</tool_call>",
        ):
            groups = deepcopy(self.groups)
            groups[0][0].update(completion=terminal, reward=0, original_reward=0)
            with self.assertRaisesRegex(ValueError, "response/reward"):
                self.audit(groups=groups)
        for score in (False, 0.01, 2, -1, None):
            groups = deepcopy(self.groups)
            groups[0][0].update(original_reward=score)
            with self.assertRaisesRegex(ValueError, "Spider export"):
                self.audit(groups=groups)
        groups = deepcopy(self.groups)
        groups[0][1]["segments"][-1]["text"] = "<think>"
        with self.assertRaisesRegex(ValueError, "segment alignment"):
            self.audit(groups=groups)

    def test_rejected_episodes_can_contribute_raw_scores_only(self):
        # The extra attempt contained 3 scored episodes (+1,-1,-1).
        text = self.text.replace(
            "reward_sample_count │ 3.2000e+01", "reward_sample_count │ 3.5000e+01", 1
        ).replace("rollout/reward │ -5.0000e-01", "rollout/reward │ -4.8571e-01", 1)
        self.audit(text)
        with self.assertRaisesRegex(ValueError, "raw Spider score"):
            self.audit(text.replace("-4.8571e-01", "-5.0000e-01"))
        with self.assertRaisesRegex(ValueError, "raw reward count"):
            self.audit(text.replace("3.5000e+01", "3.7000e+01"))

    def test_worker_metrics_are_consistent(self):
        events = [
            dict(v=v, event="actor", norm=0.271831, lr=1.7e-5)
            for v in (1, 2, 3, 4, 5)
            for _ in range(2)
        ]
        self.audit(events=events)
        for change in [dict(lr=1.9e-5), dict(norm=0.273), dict(v=3)]:
            with (
                self.subTest(change=change),
                self.assertRaisesRegex(ValueError, "optimizer observation"),
            ):
                self.audit(events=[events[0] | change] + events[1:])

    def test_explained_refill(self):
        report = self.audit()
        self.assertEqual(report["training_samples"], 160)
        self.assertEqual(report["dispatched_groups"], 41)
        self.assertEqual(report["dispatched_sessions"], 164)
        self.assertEqual(report["steps"][0]["rejected"], [13])
        self.assertEqual(report["logged_generation_tokens"], 800)

    def test_no_rejection(self):
        text = (
            self.text.replace(dispatch(13, 0), "")
            .replace("Failed to dump trajectory for task 13: trajectory is None", "")
            .replace(
                "rollout/rejected_count │ 1.0000e+00",
                "rollout/rejected_count │ 0.0000e+00",
            )
            .replace(
                "rollout/group_attempt_count │ 9.0000e+00",
                "rollout/group_attempt_count │ 8.0000e+00",
            )
        )
        self.assertEqual(self.audit(text)["rejected_groups"], 0)

    def test_bad_dispatches(self):
        warning = "Failed to dump trajectory for task 13: trajectory is None"
        for old, new in [
            (warning, ""),
            (warning, warning + "\n" + warning),
            (warning, warning.replace("13", "119")),
            (warning, warning.replace("trajectory is None", "disk full")),
            (dispatch(19, 0), ""),
            (dispatch(19, 0), dispatch(13, 0)),
            (dispatch(19, 0), dispatch(19, 1)),
            ("group_size=4", "group_size=3"),
            ("group_id=g-19 ", "group_id=g-18 "),
            ("11-s1", "11-s0"),
            ("19-s3", "12-s2"),
            ("'11-s0', ", ""),
            ("completed (ok,", "completed (error,"),
            ("Train step 2/", "Train step 1/"),
            (warning + "\n" + dispatch(19, 0), dispatch(19, 0) + "\n" + warning),
        ]:
            with self.subTest(new=new), self.assertRaises(ValueError):
                self.audit(self.text.replace(old, new, 1))

    def test_missing_extra_or_duplicate(self):
        for mutation in ["missing", "extra", "duplicate", "rejected", "substitution"]:
            groups = deepcopy(self.groups)
            if mutation == "missing":
                groups[0].pop()
            if mutation == "extra":
                groups[0].append(sample(43, 0, 0))
            if mutation == "duplicate":
                groups[0][-1] = groups[0][0]
            if mutation == "rejected":
                groups[0][-4:] = [sample(13, 0, i) for i in range(4)]
            if mutation == "substitution":
                groups[0][-4:] = [sample(66, 0, i) for i in range(4)]
            with self.subTest(mutation=mutation), self.assertRaises(ValueError):
                self.audit(groups=groups)

    def test_broken_trajectory(self):
        for index, change in [
            (0, dict(head_version=1, tail_version=1, version_rle=[[1, 5]])),
            (0, dict(version_rle=[[0, 3], [1, 2]])),
            (0, dict(sample_idx=True)),
            (0, dict(reward=float("nan"))),
            (0, dict(reward=-1)),
            (0, dict(prompt="mixed")),
            (0, dict(seqlen=13, version_rle=[[0, 6]])),
            (0, dict(completion="")),
            (0, dict(seqlen=520, version_rle=[[0, 513]])),
            (1, dict(seqlen=15)),
            (1, dict(version_rle=[[0, 4]])),
        ]:
            groups = deepcopy(self.groups)
            groups[0][index].update(change)
            with self.subTest(change=change), self.assertRaises(ValueError):
                self.audit(groups=groups)

    def test_broken_metrics(self):
        metrics = [line for line in self.text.splitlines() if line.startswith("│")]
        for line in metrics[: len(metrics) // 5]:
            for replacement in [
                "",
                line + "\n" + line,
                line.split("│")[1].strip() + " │ 123",
            ]:
                with (
                    self.subTest(metric=line, replacement=replacement),
                    self.assertRaises(ValueError),
                ):
                    events = [
                        dict(v=v, event="actor", norm=0.271831, lr=1.7e-5)
                        for v in (1, 2, 3, 4, 5)
                        for _ in range(2)
                    ]
                    self.audit(self.text.replace(line, replacement, 1), events=events)
