# Security

## Reporting a vulnerability

If you find a security flaw in bits, do not open a public issue. Report it privately:
on the repository's **Security** tab choose **Report a vulnerability**, or go to
<https://github.com/bitsorg/bits/security/advisories/new>.

Say what is affected, how to reproduce it and what an attacker gains. The report is
visible only to you and the maintainers until a fix is published.

This covers the `bits` command in this repository (the console's backend is bits-console's): for
example a way to have an unsigned binary reused, to forge an approval or a signature,
or to read or change a store without the right to. A flaw in another bits repository
can be reported the same way there, or here if that is not possible.

## Supported versions

Fixes are made on `main` and in the latest release. Earlier releases are not patched.

## What does not belong here

Vulnerabilities in the software that bits *builds* (a CVE in a package of a stack)
are the business of the community that publishes the stack. Its SBOMs and scan
results are in bits-console.
