import os
from django.core.wsgi import get_wsgi_application

from config.rehearsal_ingress import block_rehearsal_payment_ingress

os.environ.setdefault("DJANGO_SETTINGS_MODULE", "config.settings.production")

application = get_wsgi_application()
if os.environ.get("SENTINEL_REHEARSAL_BLOCK_PAYMENTS") == "1":
    application = block_rehearsal_payment_ingress(application)
