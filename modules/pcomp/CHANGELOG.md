# Changelog

## 1.0.2

- Both tests work again on a new installation: they failed with a newer version of the package that measures the distance between traces. Its version and that of Pcomp are fixed now.
- A stored result is no longer served after one of the two logs has changed.
- A p-value of zero is shown as a bound, for example "p < 0.001" with 1000 samples.

## 1.0.1

- Reads only the columns it needs, so large logs need less memory. The results are the same as before.
- Every control has a name a screen reader can read out.

## 1.0.0

- First version.
