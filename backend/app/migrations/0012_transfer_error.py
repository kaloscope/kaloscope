from tortoise import migrations
from tortoise.migrations import operations as ops
from orjson import loads
from tortoise.fields.data import JSON_DUMPS
from tortoise import fields

class Migration(migrations.Migration):
    dependencies = [('models', '0011_assistant_operations')]

    initial = False

    operations = [
        ops.AlterModelOptions(
            name='AssistantReviewDecision',
            options={'table': 'assistant_review_decision', 'app': 'models', 'unique_together': (('owner_id', 'request_id'),), 'pk_attr': 'id', 'table_description': "Keep an account's decision until its attempted change is known to have failed."},
        ),
        ops.AddField(
            model_name='DownloadTask',
            name='transfer_error',
            field=fields.JSONField(null=True, encoder=JSON_DUMPS, decoder=loads),
        ),
    ]
