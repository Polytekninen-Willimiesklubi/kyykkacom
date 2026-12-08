from django.contrib.auth.models import User
from django.core.management.base import BaseCommand, CommandError


class Command(BaseCommand):
    help = "Create a development-only admin superuser for synthetic data."

    def handle(self, *args, **options):
        username = "admin"
        if User.objects.filter(username=username).exists():
            raise CommandError(
                "The 'admin' username already exists. The existing account was not changed."
            )

        User.objects.create_superuser(
            username=username,
            email="admin@example.test",
            password="admin",
            first_name="Demo",
            last_name="Admin",
        )
        self.stdout.write(
            self.style.SUCCESS(
                "Created development admin user 'admin'. "
                "Do not use this account on a public or production database."
            )
        )
