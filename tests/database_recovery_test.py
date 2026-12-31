"""Fresh-start and native backup/recovery acceptance; disposable databases only.

Run once per engine, like the operational suite. PostgreSQL uses pg_dump and
pg_restore from the CI service container (or installed matching client tools).
This is a test drill, not a customer-data conversion or reset utility.
"""
import os
from pathlib import Path
import shutil
import sqlite3
import subprocess
import sys
import unittest
from unittest.mock import patch

from alembic import command
from alembic.config import Config
from sqlalchemy import create_engine, inspect, text
from sqlalchemy.engine import make_url

from operational_backend import create_app
from operational_concurrency_test import OperationalJourneyTests
from online.app import create_app as application_factory
from online.sql import execute_sql
from online.webv1 import register_web_v1


class RecoveryTests(OperationalJourneyTests):
    def snapshot(self):
        engine = create_engine(self.db.config.database_url)
        try:
            tables = inspect(engine).get_table_names()
            with self.db.connect() as c:
                return {table: sorted(repr(tuple(row)) for row in
                    execute_sql(c, 'SELECT * FROM "' + table + '"').fetchall())
                    for table in tables}
        finally:
            engine.dispose()

    def pg_tool(self, tool, *args, archive=None):
        parsed = make_url(self.db.config.database_url)
        self.assertTrue((parsed.database or '').endswith('_test'))
        container = os.environ.get('DBS_TEST_POSTGRES_CONTAINER')
        if container:
            invocation = ['docker', 'exec', '-i', container, tool,
                          '-U', parsed.username or 'postgres', '-d', parsed.database]
            env = os.environ.copy()
        else:
            invocation = [tool, '-h', parsed.host or 'localhost', '-p', str(parsed.port or 5432),
                          '-U', parsed.username or 'postgres', '-d', parsed.database]
            env = dict(os.environ, PGPASSWORD=parsed.password or '')
        return subprocess.run(invocation + list(args), input=archive, capture_output=True, env=env)

    def test_empty_initialisation_and_repeatable_schema_upgrade(self):
        # A separate empty store: no generated customers, accounts or Setup.
        path = Path(self.temp.name) / 'fresh-empty.sqlite'
        if self.db.dialect_name == 'sqlite':
            config = Config('alembic.ini')
            config.set_main_option('sqlalchemy.url', ('sqlite:///' + str(path)).replace('%', '%%'))
            command.upgrade(config, 'head')
            command.upgrade(config, 'head')
        empty = create_app(path, seed_demo=False)
        register_web_v1(empty)
        with empty.state.database.connect() as c:
            for table in ('companies', 'users', 'customer_records', 'enquiries', 'bookings',
                          'reservations', 'booking_payments', 'booking_refunds', 'setup_elements'):
                self.assertEqual(execute_sql(c, 'SELECT COUNT(*) FROM ' + table).fetchone()[0], 0, table)
        config = Config('alembic.ini')
        config.set_main_option('sqlalchemy.url', empty.state.database.config.database_url.replace('%', '%%'))
        command.upgrade(config, 'head')
        print('Empty initialisation and repeated upgrade verified:', self.db.dialect_name)

    def test_payment_correction_upgrade_failure_rolls_back_and_retries(self):
        from alembic import op
        # A fresh isolated store, not the current fixture or any client data.
        path = Path(self.temp.name) / 'correction-upgrade.sqlite'
        if self.db.dialect_name == 'postgresql':
            empty = create_app(path,seed_demo=False)
            target = empty.state.database.config.database_url
        else:
            target = 'sqlite:///' + str(path)
        config = Config('alembic.ini')
        config.set_main_option('sqlalchemy.url',target.replace('%','%%'))
        if self.db.dialect_name == 'postgresql':
            command.downgrade(config,'0014_finite_reservation_money')
        else:
            command.upgrade(config,'0014_finite_reservation_money')
        engine = create_engine(target)
        original = op.create_table
        def fail(name,*args,**kwargs):
            result = original(name,*args,**kwargs)
            if name == 'booking_payment_voids':
                raise RuntimeError('Injected failure after payment-correction DDL')
            return result
        try:
            with patch.object(op,'create_table',side_effect=fail):
                with self.assertRaisesRegex(RuntimeError,'Injected failure'):
                    command.upgrade(config,'head')
            self.assertNotIn('booking_payment_voids',inspect(engine).get_table_names())
            self.assertNotIn('uq_payment_correction_owner',{i['name'] for i in inspect(engine).get_indexes('booking_payments')})
            with engine.connect() as c:
                self.assertEqual(c.execute(text('SELECT version_num FROM alembic_version')).scalar_one(),'0014_finite_reservation_money')
            command.upgrade(config,'head')
            command.upgrade(config,'head')
            self.assertIn('booking_payment_voids',inspect(engine).get_table_names())
        finally:
            engine.dispose()

    def test_font_preferences_upgrade_preserves_existing_setup(self):
        from alembic import op
        path = Path(self.temp.name) / 'font-upgrade.sqlite'
        if self.db.dialect_name == 'postgresql':
            empty = create_app(path,seed_demo=False)
            target = empty.state.database.config.database_url
        else:
            target = 'sqlite:///' + str(path)
        config = Config('alembic.ini')
        config.set_main_option('sqlalchemy.url',target.replace('%','%%'))
        prior = '0015_payment_corrections'
        if self.db.dialect_name == 'postgresql':
            command.downgrade(config,prior)
        else:
            command.upgrade(config,prior)
        engine = create_engine(target)
        original = op.add_column
        def fail(table,column,*args,**kwargs):
            result = original(table,column,*args,**kwargs)
            if table == 'companies' and column.name == 'system_font':
                raise RuntimeError('Injected failure after font DDL')
            return result
        try:
            with engine.begin() as c:
                c.execute(text("INSERT INTO companies(id,name,contact_email,created_at) VALUES (10,'Existing client','existing@example.test','2026-01-01')"))
                c.execute(text("INSERT INTO setup_years(company_id,year) VALUES (10,2038)"))
            with patch.object(op,'add_column',side_effect=fail):
                with self.assertRaisesRegex(RuntimeError,'Injected failure'):
                    command.upgrade(config,'head')
            self.assertNotIn('system_font',{col['name'] for col in inspect(engine).get_columns('companies')})
            with engine.connect() as c:
                self.assertEqual(c.execute(text('SELECT version_num FROM alembic_version')).scalar_one(),prior)
            command.upgrade(config,'0016_font_preferences')
            original_create=op.create_table
            def fail_smtp(name,*args,**kwargs):
                result=original_create(name,*args,**kwargs)
                if name=='company_smtp_settings':
                    raise RuntimeError('Injected failure after SMTP table DDL')
                return result
            with patch.object(op,'create_table',side_effect=fail_smtp):
                with self.assertRaisesRegex(RuntimeError,'Injected failure'):
                    command.upgrade(config,'head')
            self.assertNotIn('company_smtp_settings',inspect(engine).get_table_names())
            with engine.connect() as c:
                self.assertEqual(c.execute(text('SELECT version_num FROM alembic_version')).scalar_one(),'0016_font_preferences')
            command.upgrade(config,'0017_company_smtp')
            def fail_template(name,*args,**kwargs):
                result=original_create(name,*args,**kwargs)
                if name=='email_templates':
                    raise RuntimeError('Injected failure after template DDL')
                return result
            with patch.object(op,'create_table',side_effect=fail_template):
                with self.assertRaisesRegex(RuntimeError,'Injected failure'):
                    command.upgrade(config,'head')
            self.assertNotIn('email_templates',inspect(engine).get_table_names())
            with engine.connect() as c:
                self.assertEqual(c.execute(text('SELECT version_num FROM alembic_version')).scalar_one(),'0017_company_smtp')
            command.upgrade(config,'0018_email_templates')
            def fail_automation(name,*args,**kwargs):
                result=original_create(name,*args,**kwargs)
                if name=='email_automation_dispatches':
                    raise RuntimeError('Injected failure after automation DDL')
                return result
            with patch.object(op,'create_table',side_effect=fail_automation):
                with self.assertRaisesRegex(RuntimeError,'Injected failure'):
                    command.upgrade(config,'head')
            self.assertNotIn('email_automation_rules',inspect(engine).get_table_names())
            self.assertNotIn('email_automation_dispatches',inspect(engine).get_table_names())
            with engine.connect() as c:
                self.assertEqual(c.execute(text('SELECT version_num FROM alembic_version')).scalar_one(),'0018_email_templates')
            command.upgrade(config,'0019_email_automation')
            def fail_pause(name,*args,**kwargs):
                result=original_create(name,*args,**kwargs)
                if name=='company_email_automation':
                    raise RuntimeError('Injected failure after pause DDL')
                return result
            with patch.object(op,'create_table',side_effect=fail_pause):
                with self.assertRaisesRegex(RuntimeError,'Injected failure'):
                    command.upgrade(config,'head')
            self.assertNotIn('company_email_automation',inspect(engine).get_table_names())
            with engine.connect() as c:
                self.assertEqual(c.execute(text('SELECT version_num FROM alembic_version')).scalar_one(),'0019_email_automation')
            command.upgrade(config,'head')
            command.upgrade(config,'head')
            self.assertIn('company_email_automation',inspect(engine).get_table_names())
            self.assertIn('email_automation_dispatches',inspect(engine).get_table_names())
            self.assertIn('email_templates',inspect(engine).get_table_names())
            self.assertIn('company_smtp_settings',inspect(engine).get_table_names())
            with engine.connect() as c:
                self.assertEqual(c.execute(text('SELECT COUNT(*) FROM company_smtp_settings')).scalar_one(),0)
                row=c.execute(text('SELECT name,contact_email,system_font,email_font FROM companies WHERE id=10')).one()
                self.assertEqual(tuple(row),('Existing client','existing@example.test','Arial','Arial'))
                self.assertEqual(c.execute(text('SELECT year FROM setup_years WHERE company_id=10')).scalar_one(),2038)
        finally:
            engine.dispose()

    def test_native_backup_restore_and_failed_restore_recovery(self):
        # Generate representative records through the existing HTTP acceptance
        # journey: customer, enquiry, payment, amendment, cancellation, refund,
        # shared history and two-tenant access checks. No historical import.
        self.test_full_http_journey_with_competing_writers()
        rid = self.scalar('SELECT id FROM reservations WHERE company_id=:tenant',(self.cid,))
        pid = self.scalar('SELECT id FROM booking_payments WHERE company_id=:tenant',(self.cid,))
        correction = self.clients[0].post(f'/operations/reservations/{rid}/payments/{pid}/correct',data={
            'csrf':self.csrf(),'reason':'Backup drill receipt correction','acknowledge':'yes',
            'replacement_amount':'200','payment_method_id':str(self.cash),'payment_date':'2038-05-01'},follow_redirects=False)
        self.assertEqual(correction.status_code,303,correction.text)
        self.assertEqual(self.scalar('SELECT COUNT(*) FROM booking_payment_voids WHERE company_id=:tenant',(self.cid,)),1)
        fonts = self.clients[0].post('/setup/presentation',data={
            'csrf':self.csrf(),'system_font':'Georgia','email_font':'Verdana'},follow_redirects=False)
        self.assertEqual(fonts.status_code,303,fonts.text)
        from cryptography.fernet import Fernet
        from online.webv1_customer_communications import delivery_config
        key=Fernet.generate_key().decode()
        with patch.dict(os.environ,DBS_SMTP_ENCRYPTION_KEY=key):
            smtp=self.clients[0].post('/setup/email-configuration',data={
                'csrf':self.csrf(),'client_id':str(self.cid),'revision':'','host':'smtp.example.test',
                'port':'465','tls_mode':'implicit','sender':'sender@example.test','username':'test-user',
                'password':'backup-test-only','enabled':'1'},follow_redirects=False)
            self.assertEqual(smtp.status_code,303,smtp.text)
        created=self.clients[0].post('/setup/email-templates',data={
            'csrf':self.csrf(),'name':'Backup template','subject':'Booking {{booking_reference}}',
            'body':'Hello {{customer_name}}','copy_recipients':'copy@example.test','active':'yes'},follow_redirects=False)
        self.assertEqual(created.status_code,303,created.text)
        before = self.snapshot()
        if self.db.dialect_name == 'postgresql':
            with self.db.connect() as c:
                schema = execute_sql(c, 'SELECT current_schema()').fetchone()[0]
            self.assertRegex(schema, r'^dbs_workflow_[a-f0-9]{32}$')
            dumped = self.pg_tool('pg_dump', '--format=custom', '--schema=' + schema)
            self.assertEqual(dumped.returncode, 0, dumped.stderr.decode())
            self.assertTrue(dumped.stdout.startswith(b'PGDMP'))
            # Release all app connections before simulated loss of ONLY this
            # randomly named test schema. Setup in every other schema is intact.
            self.db.engine.dispose()
            with self.db.engine.begin() as c:
                c.execute(text('DROP SCHEMA ' + schema + ' CASCADE'))
            failed = self.pg_tool('pg_restore', '--single-transaction', '--exit-on-error',
                                 archive=dumped.stdout[:len(dumped.stdout)//2])
            self.assertNotEqual(failed.returncode, 0)
            with self.db.engine.connect() as c:
                self.assertEqual(c.execute(text('SELECT COUNT(*) FROM information_schema.tables WHERE table_schema=:schema'),
                                           {'schema': schema}).scalar_one(), 0)
            restored = self.pg_tool('pg_restore', '--single-transaction', '--exit-on-error', archive=dumped.stdout)
            self.assertEqual(restored.returncode, 0, restored.stderr.decode())
        else:
            archive = Path(self.temp.name) / 'verified-backup.sqlite'
            with sqlite3.connect(self.db.path) as source, sqlite3.connect(archive) as target:
                source.backup(target)
                self.assertEqual(target.execute('PRAGMA integrity_check').fetchone()[0], 'ok')
            corrupt = Path(self.temp.name) / 'corrupt.sqlite'
            corrupt.write_bytes(archive.read_bytes()[:100])
            with self.assertRaises(sqlite3.DatabaseError):
                with sqlite3.connect(corrupt) as bad:
                    bad.execute('PRAGMA integrity_check').fetchall()
            # A rejected backup must not have touched the working database.
            self.assertEqual(self.snapshot(), before)
            self.db.path.unlink()
            with sqlite3.connect(archive) as source, sqlite3.connect(self.db.path) as target:
                source.backup(target)
                self.assertEqual(target.execute('PRAGMA foreign_key_check').fetchall(), [])
        self.assertEqual(self.snapshot(), before)
        # Restart, then exercise writes: restored sequence values must work too.
        restarted = create_app(self.db.path or Path(self.temp.name) / 'operational.sqlite', seed_demo=False)
        register_web_v1(restarted)
        self.assertEqual(restarted.state.database.dialect_name, self.db.dialect_name)
        self.assertIn('font-family: Georgia, Times, serif',self.clients[0].get('/setup').text)
        with patch.dict(os.environ,DBS_SMTP_ENCRYPTION_KEY=key):
            self.assertEqual(delivery_config(self.cid,restarted.state.database)['password'],'backup-test-only')
        self.new_element('After restore: sequence continuity')
        rid = int(self.scalar('SELECT id FROM reservations WHERE company_id=:tenant', (self.cid,)))
        response = self.clients[0].post(f'/operations/reservations/{rid}/refunds', data={
            'csrf': self.csrf(), 'amount': '25', 'refund_date': '2038-05-03', 'method': 'Cash',
            'reference': 'After restore', 'acknowledge': 'yes'}, follow_redirects=False)
        self.assertEqual(response.status_code, 303, response.text)
        self.assertEqual(self.scalar('SELECT SUM(amount) FROM booking_refunds WHERE company_id=:tenant', (self.cid,)), 175)
        self.assertEqual(self.clients[0].get(f'/operations/reservations/{rid}').status_code, 200)
        print('Native backup, failed restore, exact data recovery and subsequent writes verified:', self.db.dialect_name)

    def test_packaged_sources_migrate_and_launch(self):
        # Mirror the executable source layout shipped by the Windows workflow;
        # neither a developer checkout nor tests are available to the launcher.
        stage = Path(self.temp.name) / 'package'
        stage.mkdir()
        for folder in ('online', 'migrations'):
            shutil.copytree(folder, stage / folder, ignore=shutil.ignore_patterns('__pycache__'))
        for filename in ('run_online.py', 'alembic.ini', 'requirements-online.txt'):
            shutil.copy2(filename, stage / filename)
        package_url = self.db.config.database_url if self.db.dialect_name == 'postgresql' else 'sqlite:///' + str(stage / 'package-fresh.sqlite')
        env = dict(os.environ, DIRECTBOOKING_DATABASE_URL=package_url,
                   DIRECTBOOKING_ENV='test', DIRECTBOOKING_SEED_DEMO='0')
        migrated = subprocess.run([sys.executable, '-m', 'alembic', 'upgrade', 'head'],
                                  cwd=stage, env=env, capture_output=True, text=True)
        self.assertEqual(migrated.returncode, 0, migrated.stderr)
        self.test_actual_launcher_uses_the_configured_database(test_root=stage, database_url=package_url)
        print('Packaged migration sources and real launcher verified:', self.db.dialect_name)

    def test_connection_failure_is_explicit_and_connection_can_recover(self):
        if self.db.dialect_name == 'postgresql':
            # Return a connection to the pool, then terminate it from a separate
            # test connection; pool_pre_ping must replace it transparently.
            with self.db.engine.connect() as c:
                old_pid = c.execute(text('SELECT pg_backend_pid()')).scalar_one()
            admin = create_engine(os.environ['DBS_TEST_POSTGRES_URL'])
            try:
                with admin.begin() as c:
                    self.assertTrue(c.execute(text('SELECT pg_terminate_backend(:pid)'), {'pid': old_pid}).scalar_one())
                with self.db.engine.connect() as c:
                    self.assertNotEqual(c.execute(text('SELECT pg_backend_pid()')).scalar_one(), old_pid)
            finally:
                admin.dispose()
            broken = make_url(self.db.config.database_url).update_query_dict(
                {'options': '-csearch_path=dbs_missing_schema', 'connect_timeout': '2'}).render_as_string(hide_password=False)
            unreachable = make_url(broken).set(host='127.0.0.1', port=1).render_as_string(hide_password=False)
            sentinel = Path(self.temp.name) / 'must-not-fallback.sqlite'
            for url in (broken, unreachable):
                with patch.dict(os.environ, DIRECTBOOKING_DATABASE_URL=url,
                                DIRECTBOOKING_DB=str(sentinel), DIRECTBOOKING_ENV='test',
                                DIRECTBOOKING_SEED_DEMO='0'):
                    with self.assertRaises(Exception):
                        application_factory(seed_demo=False)
                self.assertFalse(sentinel.exists())
        # The launcher startup/health path is exercised by the operational suite;
        # verify ordinary transactions still work after these failures.
        self.assertGreater(self.scalar('SELECT COUNT(*) FROM companies'), 0)
        print('Explicit failure and connection recovery verified:', self.db.dialect_name)


if __name__ == '__main__':
    names = ('test_payment_correction_upgrade_failure_rolls_back_and_retries',
             'test_font_preferences_upgrade_preserves_existing_setup',
             'test_empty_initialisation_and_repeatable_schema_upgrade',
             'test_native_backup_restore_and_failed_restore_recovery',
             'test_connection_failure_is_explicit_and_connection_can_recover',
             'test_packaged_sources_migrate_and_launch')
    result = unittest.TextTestRunner(verbosity=2).run(unittest.TestSuite(RecoveryTests(name) for name in names))
    sys.exit(not result.wasSuccessful())
