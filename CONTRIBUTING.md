# Contributing to AI Organism

Thanks for your interest in contributing! Bug reports, fixes, docs, tests,
and features are all welcome.

## Quick start

1. Fork the repo and create a branch from `main`.
2. Install dev dependencies: `pip install -e ".[dev,dashboard]"`
3. Make your change, with tests where it makes sense.
4. Run the suite: `pytest`
5. Open a pull request with a clear description of what and why.

For larger changes, please open an issue first so we can agree on the
direction before you invest significant time.

## Licensing of contributions

AI Organism is licensed under the [Apache License 2.0](LICENSE).
By submitting a contribution, you agree that it is provided under the same
license (Apache-2.0, "inbound = outbound"), as described in Section 5 of
the License.

## Developer Certificate of Origin (DCO)

We require every commit to be signed off, certifying the
[Developer Certificate of Origin](https://developercertificate.org/) —
i.e., that you wrote the code or otherwise have the right to submit it
under the project license.

Sign off by adding `-s` to your commits:

```
git commit -s -m "Fix scheduler race in task.close"
```

This appends a line like:

```
Signed-off-by: Your Name <your@email.example>
```

Pull requests with unsigned commits will be asked to rebase with sign-offs
before merging.

## Project stewardship

The project, including the "AI Organism" name and branding, is
maintained and stewarded by Aaryan Bobde. The trademarks are not
covered by the Apache-2.0 license (see the [NOTICE](NOTICE) file).

## Security issues

Please do **not** open public issues for security vulnerabilities — see
[SECURITY.md](SECURITY.md) for the private reporting process.

## Contact

Questions, ideas, partnership or commercial inquiries:
**theaiorganism@gmail.com**
