# PR checks: Copilot review and SonarCloud

What a pull request goes through on GitHub besides review by a person, and how to read it
with `gh` and the SonarCloud API. The repository and the Sonar project are public, so
nothing here needs a token beyond `gh auth`.

## CI checks on a PR

`gh pr checks <number>` lists `test` twice (the `push` run and the `pull_request` run of
`.github/workflows/test.yml`), `hassfest` and `hacs` (`validate.yml`) and `SonarCloud Code
Analysis`. The Sonar scan runs inside the `pull_request` `test` job with
`-Dsonar.qualitygate.wait=true`, so that job fails when the quality gate fails. The
SonarCloud app also comments on the PR ("Quality Gate passed" or "failed").

## Request a Copilot review

`gh pr edit --add-reviewer @copilot` does not work for reviewers (gh 2.83.2: `@copilot` is
supported for assignees only). Use the REST API:

```bash
gh api --method POST repos/plebann/EnergyOptimizer/pulls/<number>/requested_reviewers \
  -f 'reviewers[]=copilot-pull-request-reviewer[bot]'
```

The response and the `requested_reviewers` list stay empty for a bot. Confirm the request
in the timeline instead; the reviewer is `Copilot`:

```bash
gh api repos/plebann/EnergyOptimizer/issues/<number>/timeline \
  --jq '.[] | select(.event=="review_requested") | {actor: .actor.login, reviewer: .requested_reviewer.login}'
```

The review arrives as one `COMMENTED` review by `copilot-pull-request-reviewer[bot]`,
about two to three minutes after the request on #155. It never counts as an approval
(`reviewDecision` stays empty). Its inline comments are review threads; list them with the
GraphQL `reviewThreads` query in `.agents/skills/github-pr-workflow/SKILL.md`. No comments
and no threads means it found nothing.

## Read the SonarCloud result

The project key is `plebann_EnergyOptimizer` (`sonar-project.properties`). The pull request
gate: new-code coverage of at least 80%, duplication of at most 3%, reliability, security
and maintainability rated A, security hotspots reviewed 100%.

```bash
S=https://sonarcloud.io/api; P=plebann_EnergyOptimizer; N=<number>
curl -s "$S/qualitygates/project_status?projectKey=$P&pullRequest=$N"       # the gate and each condition
curl -s "$S/issues/search?componentKeys=$P&pullRequest=$N&resolved=false"    # open issues; the target is 0
curl -s "$S/hotspots/search?projectKey=$P&pullRequest=$N"
curl -s "$S/measures/component?component=$P&pullRequest=$N&metricKeys=new_coverage,new_lines_to_cover,new_uncovered_lines,new_conditions_to_cover,new_uncovered_conditions,new_duplicated_lines_density,new_violations"
```

To find the lines that lack coverage, list the files with
`measures/component_tree?component=$P&pullRequest=$N&metricKeys=new_uncovered_lines,new_uncovered_conditions&strategy=leaves&qualifiers=FIL`,
then read one file with `sources/lines?key=<file key>&pullRequest=$N&from=1&to=1500` and
keep the lines where `isNew` is true and `lineHits` is 0 or `coveredConditions` is below
`conditions`.

`scripts/new-code-coverage.sh` shows the same lines before the push: it lists the changed lines
(untracked files included) that `coverage.xml` shows as not run. It counts lines only, so
the branch Sonar reported on #155 (`sell_base.py:467`) is not in its list; the three
uncovered lines (:499, :511, :563) are.
