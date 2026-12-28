"""Settings for Django's own test runner in the temporary calibration cluster."""
import os

DATABASES = {
    alias: {"ENGINE": "django.db.backends.postgresql", "NAME": "django_" + alias,
            "HOST": os.environ["ZDB_REFERENCE_SOCKET"], "USER": "postgres"}
    for alias in ("default", "other")
}
SECRET_KEY = "disposable-test-runner"
DEFAULT_AUTO_FIELD = "django.db.models.AutoField"
USE_TZ = False
