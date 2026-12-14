# mpv-scripts. Run `just` for the list, `just <recipe> --help` for flags.
python := env_var_or_default("PYTHON", "python3")

default:
    @just --list

# Full pipeline: validate, report, update sources, clean, rebuild atomically.
sync *ARGS:
    {{python}} mpvctl.py sync {{ARGS}}

# Read-only preflight: config dry-run + source status. --offline skips network.
check *ARGS:
    {{python}} mpvctl.py check {{ARGS}}

# Validate configs/manifest; dry-run mklink; only reports errors.
check-config *ARGS:
    {{python}} mpvctl.py check-config {{ARGS}}

# Report source status (git behind/dirty, downloads changed).
check-update *ARGS:
    {{python}} mpvctl.py check-update {{ARGS}}

# Remove sources/ and downloads/ entries no config references.
clean *ARGS:
    {{python}} mpvctl.py clean {{ARGS}}

# Update sources/ and downloads/ only (no relink).
fetch *ARGS:
    {{python}} mpvctl.py fetch {{ARGS}}

# Rebuild every group from configs, atomically. No network.
mklink *ARGS:
    {{python}} mpvctl.py mklink {{ARGS}}

# Show effective packages per group.
status:
    {{python}} mpvctl.py status
