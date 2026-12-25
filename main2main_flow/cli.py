"""CLI entry-point for ``kickoff`` console script."""
import argparse

from main2main_flow.flow import Main2MainFlow


def kickoff():
    parser = argparse.ArgumentParser(description="Run Main2Main Flow")
    parser.add_argument("--vllm-path", default=None,
                        help="Local path or GitHub URL for the vllm repo")
    parser.add_argument("--vllm-ascend-path", default=None,
                        help="Local path or GitHub URL for the vllm-ascend repo")
    parser.add_argument("--target-commit", default=None,
                        help="Target vllm commit SHA to upgrade to (default: vllm HEAD)")
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--release-only", action="store_true", help="Find the latest stable release")
    mode.add_argument("--target-release", help="Select an exact upstream tag, including release candidates")
    parser.add_argument("--include-rc", action="store_true", help="Include release candidates in automatic selection")
    args = parser.parse_args()
    if args.include_rc and not args.release_only:
        parser.error("--include-rc requires --release-only")
    if args.target_release == "":
        parser.error("--target-release requires a tag")
    if (args.release_only or args.target_release) and args.target_commit is not None:
        parser.error("release upgrades cannot change the development commit")

    inputs = {}
    if args.vllm_path:
        inputs["vllm_path"] = args.vllm_path
    if args.vllm_ascend_path:
        inputs["vllm_ascend_path"] = args.vllm_ascend_path
    if args.target_commit:
        inputs["target_commit"] = args.target_commit

    if args.release_only or args.target_release:
        inputs.update(release_only=True, target_release=args.target_release or "", include_rc=args.include_rc)

    flow = Main2MainFlow()
    flow.run(inputs if inputs else None)
