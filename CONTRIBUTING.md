# Contributing to ODBA

ODBA is a public repository. Keep credentials and account-specific AWS
information out of it, including examples, logs, staged files, commit
messages and pull request descriptions. Follow the project's existing
ticket, independent-review and human merge gates.

## Protect local secrets (DBDP-165)

The root `.gitignore` covers environment files, AWS configuration directories,
private-key file extensions, credential files and Terraform state. These
patterns are a guardrail for new, untracked files, not a security scanner;
they do **not** untrack a file or erase earlier history. Never force-add a
secret. Before committing, inspect the staged filenames and diff for
unexpected private material. Keep all actual credentials and AWS
account-specific configuration outside the public repository.

Verify the ignore patterns using synthetic paths only, from the repository
root (none of these paths needs to exist):

```sh
git check-ignore -v -n -- .env .env.local .aws/config nested/.aws/credentials sample.pem sample.key credentials nested/example.credentials terraform.tfstate terraform.tfstate.backup
```

Expect exactly ten output lines, each naming a matching ignore rule. A
line with an empty rule (`::`) is a non-match and fails this check. Check
that ordinary source and public documentation are not ignored. Do not
create or test with actual credentials.

## Use an approved noreply identity for future commits

Use a non-personal noreply address for every ODBA commit. Except for the
approved Claude cloud treatment below, set the noreply email shown in the
GitHub account's
[email settings](https://github.com/settings/emails) **before making a
commit**. Replace the placeholder with that account's exact GitHub-provided
address; do not put a personal email in this file or use a made-up identity.

```sh
git config --local user.email "<GitHub-provided noreply email>"
git var GIT_AUTHOR_IDENT
git var GIT_COMMITTER_IDENT
```

The two identity checks must show a GitHub noreply address
(`@users.noreply.github.com`). An environment override can supersede local
configuration: stop if either identity differs. For a connector-based
commit, verify the resulting author and committer metadata before
publishing the commit on a branch.

Under the recorded DBDP-165 owner decision, Claude's cloud sessions may
use `noreply@anthropic.com` for both author and committer. The repository
owner's current GitHub web-merge workflow counts when the web merge has a
GitHub noreply author and GitHub's platform committer. A web merge does
not test a local checkout; configure and check any future local checkout
before its first commit.

Once a normal new commit is made, verify its author and committer metadata
on that exact SHA using the applicable approved treatment; record only
PASS/FAIL and the commit SHA on DBDP-165. Do not paste a personal email or
make a dummy public commit solely to test identity. A successful check
for one committer is not a check for all three and no past commits should
be rewritten.

## Verify repository secret scanning

A repository owner should check the actual Secret scanning status in
the GitHub repository's Settings > Security (Code security / Secret
protection, as displayed). Record the date and enabled/disabled status on
DBDP-165. A public repository being eligible for free secret scanning does
not by itself prove its current setting is enabled. If the state is not
visible, record it as unverified. Do not copy alert details or actual
secret values into this repository or the ticket.

No history rewrite, branch protection change, credential testing,
AWS access or deployment is part of DBDP-165.
