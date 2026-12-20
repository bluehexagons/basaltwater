# Admin package and service qualification

The [Admin workflow](../services/web-panel-setup.md#admin-controls) was exercised on disposable
Debian 13 guests through verified HTTPS, independent approval and real root
workers. Correlate terminal worker outcomes with the original approval.

| Case | Verified result |
| --- | --- |
| Package-changing Admin update | At `176caeff62ad`, anonymous and cross-password access, invalid CSRF and replay were refused. A bad index stopped before upgrade. A real APT lock delayed an approved leaf-package upgrade, and a separately approved repeat was a no-op. |
| Admin service restart and conffile conflict | At `3c6fd7fa`, a signed fixture package preserved a locally edited conffile and data, saved the packaged default and restarted its owned daemon once. The next approved update made no changes. |
| Admin failed maintainer hook and recovery | At `785c3ffd`, the worker surfaced the failed hook and retained half-configured package state. After correcting the fixture failure, a new approval completed configuration and restarted the daemon with its prior data and config. |

<a id="package-changing-admin-update"></a>
<a id="admin-service-restart-and-conffile-conflict"></a>
<a id="admin-failed-maintainer-hook-and-recovery"></a>

Distribution service/kernel packages, interactive browser, uncertain dispatch,
interruption and power loss require separate qualification.
