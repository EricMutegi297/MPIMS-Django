from django.db import migrations


def generate_existing_unit_codes(apps, schema_editor):
    Unit = apps.get_model("formations", "Unit")
    database = schema_editor.connection.alias
    pending = []

    units = Unit.objects.using(database).only("id", "service").order_by("id")
    for unit in units.iterator():
        unit.code = f"{unit.service}-{unit.pk:04d}"
        pending.append(unit)
        if len(pending) >= 500:
            Unit.objects.using(database).bulk_update(pending, ["code"], batch_size=500)
            pending = []

    if pending:
        Unit.objects.using(database).bulk_update(pending, ["code"], batch_size=500)


class Migration(migrations.Migration):

    dependencies = [
        ("formations", "0011_alter_company_battalion"),
    ]

    operations = [
        migrations.RunPython(generate_existing_unit_codes, migrations.RunPython.noop),
    ]
