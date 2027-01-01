# SPDX-License-Identifier: Apache-2.0
"""A step that several workflows have."""

# For an upload that also runs after a failure. Else it would take the file of the change.
NO_OUTPUTS = "steps.no_outputs.outcome == 'success'"


def refusing_step(names: str, **keys: str) -> dict:
    """The step after the checkout of a job that uploads the files with these names."""
    return {
        "name": "Refuse a change that contains an output file of this job",
        "id": "no_outputs",
        **keys,
        "run": f"for name in {names}; do\n"
        '  if [ -e "$name" ] || [ -L "$name" ]; then\n'
        '    echo "::error::The change contains $name. Remove it, because this job writes it."\n'
        "    exit 1\n"
        "  fi\n"
        "done\n",
    }
