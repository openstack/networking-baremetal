# Copyright (c) 2026 Red Hat, Inc.
#
#    Licensed under the Apache License, Version 2.0 (the "License"); you may
#    not use this file except in compliance with the License. You may obtain
#    a copy of the License at
#
#         http://www.apache.org/licenses/LICENSE-2.0
#
#    Unless required by applicable law or agreed to in writing, software
#    distributed under the License is distributed on an "AS IS" BASIS, WITHOUT
#    WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied. See the
#    License for the specific language governing permissions and limitations
#    under the License.

"""OVN client connections for agent."""

from oslo_config import cfg
from oslo_log import log as logging
from ovs import stream
from ovsdbapp.backend.ovs_idl import connection
from ovsdbapp.backend.ovs_idl import event as row_event
from ovsdbapp.backend.ovs_idl import idlutils
from ovsdbapp.schema.ovn_northbound import impl_idl as nb_impl_idl
from ovsdbapp.schema.ovn_southbound import impl_idl as sb_impl_idl

CONF = cfg.CONF
LOG = logging.getLogger(__name__)

_OVN_NB_IDL = None
_OVN_SB_IDL = None
_OVN_NB_EVENT_IDL = None


class AgentOvnNbIdl(connection.OvsdbIdl):
    """Custom OVN NB IDL with event handler support for agent.

    Extends the standard OvsdbIdl to add RowEvent notification support.
    This allows the agent to watch for specific OVN database changes
    (e.g., localnet port creation) and trigger immediate reconciliation.
    """

    def __init__(self, remote, schema, **kwargs):
        self.notify_handler = row_event.RowEventHandler()
        super().__init__(remote, schema, **kwargs)

    def notify(self, event, row, updates=None):
        """Called by IDL when database changes occur.

        Forwards notifications to registered RowEvent handlers.
        """
        self.notify_handler.notify(event, row, updates)


class AgentOvnSbIdl(connection.OvsdbIdl):
    """Custom OVN SB IDL with event handler support for agent.

    Extends the standard OvsdbIdl to add RowEvent notification support.
    This allows the agent to watch for specific OVN database changes
    and trigger immediate reconciliation if needed.
    """

    def __init__(self, remote, schema, **kwargs):
        self.notify_handler = row_event.RowEventHandler()
        super().__init__(remote, schema, **kwargs)

    def notify(self, event, row, updates=None):
        """Called by IDL when database changes occur.

        Forwards notifications to registered RowEvent handlers.
        """
        self.notify_handler.notify(event, row, updates)


def snapshot_table_rows(idl, table_name, attempts=3):
    """Return a stable list of the rows in an IDL table.

    The IDL monitor thread updates the rows mapping whenever OVSDB
    changes arrive, so iterating the live view from another thread
    can raise RuntimeError (dictionary changed size during iteration).
    Copy the rows into a list, retrying a few times if the table
    changes mid-copy. If it keeps changing, let the error propagate
    so callers abort and retry on the next cycle rather than act on
    an incomplete view of the table.

    :param idl: OVSDB IDL connection (OVN NB or SB API)
    :param table_name: Name of the table to snapshot
    :param attempts: Number of copy attempts before the error is
                     raised to the caller
    :returns: list of the rows in the table
    :raises RuntimeError: if the table keeps changing between copy
                          attempts
    """
    table = idl.tables[table_name]
    for attempt in range(1, attempts):
        try:
            return list(table.rows.values())
        except RuntimeError:
            LOG.debug("Table %s changed during snapshot (attempt %d "
                      "of %d)", table_name, attempt, attempts)
    # Final attempt, let RuntimeError propagate to the caller.
    return list(table.rows.values())


def _configure_ovn_ssl():
    """Configure SSL settings for OVN connections.

    Reads SSL certificate configuration from [ovn] section and sets
    up the OVS Stream SSL parameters. This must be called before
    creating any IDL connections when using SSL.
    """
    try:
        if not hasattr(CONF, 'ovn'):
            return

        # Set SSL CA certificate if configured
        if hasattr(CONF.ovn, 'ovn_sb_ca_cert') and CONF.ovn.ovn_sb_ca_cert:
            stream.Stream.ssl_set_ca_cert_file(CONF.ovn.ovn_sb_ca_cert)
            LOG.debug("Configured OVN SSL CA cert: %s",
                      CONF.ovn.ovn_sb_ca_cert)

        # Set SSL client certificate if configured
        if (hasattr(CONF.ovn, 'ovn_sb_certificate')
                and CONF.ovn.ovn_sb_certificate):
            stream.Stream.ssl_set_certificate_file(
                CONF.ovn.ovn_sb_certificate)
            LOG.debug("Configured OVN SSL certificate: %s",
                      CONF.ovn.ovn_sb_certificate)

        # Set SSL private key if configured
        if (hasattr(CONF.ovn, 'ovn_sb_private_key')
                and CONF.ovn.ovn_sb_private_key):
            stream.Stream.ssl_set_private_key_file(
                CONF.ovn.ovn_sb_private_key)
            LOG.debug("Configured OVN SSL private key: %s",
                      CONF.ovn.ovn_sb_private_key)

    except (cfg.NoSuchOptError, AttributeError) as e:
        LOG.debug("Could not configure OVN SSL settings: %s", e)


def _get_ovn_nb_connection():
    """Get OVN NB connection string from config with fallback.

    Priority order:
    1. [l2vni] ovn_nb_connection (explicit agent override)
    2. [ovn] ovn_nb_connection (shared Neutron ML2 config)
    3. Hardcoded default: tcp:127.0.0.1:6641

    :returns: OVN NB connection string (comma-separated if multiple)
    """
    # If explicitly set in [l2vni], use it
    if CONF.l2vni.ovn_nb_connection is not None:
        conn = CONF.l2vni.ovn_nb_connection
        # Convert list to comma-separated string for ovsdbapp
        if isinstance(conn, list):
            return ','.join(conn)
        return conn

    # Try to read from [ovn] section (Neutron ML2 config)
    try:
        if hasattr(CONF, 'ovn') and hasattr(CONF.ovn, 'ovn_nb_connection'):
            ovn_conn = CONF.ovn.ovn_nb_connection
            if ovn_conn:
                # Neutron's ovn_nb_connection is a ListOpt for HA support
                # Convert to comma-separated string if it's a list
                if isinstance(ovn_conn, list):
                    ovn_conn = ','.join(ovn_conn)
                LOG.debug("Using OVN NB connection from [ovn] section: %s",
                          ovn_conn)
                return ovn_conn
    except (cfg.NoSuchOptError, AttributeError):
        pass

    # Fallback to hardcoded default
    LOG.debug("Using default OVN NB connection: tcp:127.0.0.1:6641")
    return 'tcp:127.0.0.1:6641'


def _get_ovn_sb_connection():
    """Get OVN SB connection string from config with fallback.

    Priority order:
    1. [l2vni] ovn_sb_connection (explicit agent override)
    2. [ovn] ovn_sb_connection (shared Neutron ML2 config)
    3. Hardcoded default: tcp:127.0.0.1:6642

    :returns: OVN SB connection string (comma-separated if multiple)
    """
    # If explicitly set in [l2vni], use it
    if CONF.l2vni.ovn_sb_connection is not None:
        conn = CONF.l2vni.ovn_sb_connection
        # Convert list to comma-separated string for ovsdbapp
        if isinstance(conn, list):
            return ','.join(conn)
        return conn

    # Try to read from [ovn] section (Neutron ML2 config)
    try:
        if hasattr(CONF, 'ovn') and hasattr(CONF.ovn, 'ovn_sb_connection'):
            ovn_conn = CONF.ovn.ovn_sb_connection
            if ovn_conn:
                # Neutron's ovn_sb_connection is a ListOpt for HA support
                # Convert to comma-separated string if it's a list
                if isinstance(ovn_conn, list):
                    ovn_conn = ','.join(ovn_conn)
                LOG.debug("Using OVN SB connection from [ovn] section: %s",
                          ovn_conn)
                return ovn_conn
    except (cfg.NoSuchOptError, AttributeError):
        pass

    # Fallback to hardcoded default
    LOG.debug("Using default OVN SB connection: tcp:127.0.0.1:6642")
    return 'tcp:127.0.0.1:6642'


def _get_ovn_ovsdb_timeout():
    """Get OVN OVSDB timeout from config with fallback.

    Priority order:
    1. [l2vni] ovn_ovsdb_timeout (explicit agent override)
    2. [ovn] ovsdb_connection_timeout (shared Neutron ML2 config)
    3. Hardcoded default: 180

    :returns: OVN OVSDB timeout in seconds
    """
    # If explicitly set in [l2vni], use it
    if CONF.l2vni.ovn_ovsdb_timeout is not None:
        return CONF.l2vni.ovn_ovsdb_timeout

    # Try to read from [ovn] section (Neutron ML2 config)
    try:
        if (hasattr(CONF, 'ovn')
                and hasattr(CONF.ovn, 'ovsdb_connection_timeout')):
            ovn_timeout = CONF.ovn.ovsdb_connection_timeout
            if ovn_timeout:
                LOG.debug("Using OVN OVSDB timeout from [ovn] section: %d",
                          ovn_timeout)
                return ovn_timeout
    except (cfg.NoSuchOptError, AttributeError):
        pass

    # Fallback to hardcoded default
    LOG.debug("Using default OVN OVSDB timeout: 180")
    return 180


def get_ovn_nb_idl():
    """Get OVN Northbound IDL connection.

    :returns: OVN NB API instance
    """
    global _OVN_NB_IDL

    if _OVN_NB_IDL is None:
        try:
            # Get connection string from config (with fallback to [ovn])
            conn_string = _get_ovn_nb_connection()
            timeout = _get_ovn_ovsdb_timeout()
            LOG.debug("Connecting to OVN NB: %s", conn_string)

            # Configure SSL if using SSL connections
            _configure_ovn_ssl()

            # Create IDL connection
            helper = idlutils.get_schema_helper(conn_string,
                                                'OVN_Northbound')
            helper.register_all()

            # Create custom IDL instance with event handler support
            idl = AgentOvnNbIdl(conn_string, helper)

            ovn_conn = connection.Connection(
                idl,
                timeout=timeout
            )
            ovn_conn.start()

            # Create and store the NB API implementation
            _OVN_NB_IDL = nb_impl_idl.OvnNbApiIdlImpl(ovn_conn)
            LOG.info("Connected to OVN Northbound database")

        except Exception:
            LOG.info("Unable to connect to OVN Northbound database at %s: "
                     "(OVN may not be configured)", conn_string,
                     exc_info=True)
            raise

    return _OVN_NB_IDL


def get_ovn_sb_idl():
    """Get OVN Southbound IDL connection.

    :returns: OVN SB API instance
    """
    global _OVN_SB_IDL

    if _OVN_SB_IDL is None:
        try:
            # Get connection string from config (with fallback to [ovn])
            conn_string = _get_ovn_sb_connection()
            timeout = _get_ovn_ovsdb_timeout()
            LOG.debug("Connecting to OVN SB: %s", conn_string)

            # Configure SSL if using SSL connections
            _configure_ovn_ssl()

            # Create IDL connection
            helper = idlutils.get_schema_helper(conn_string,
                                                'OVN_Southbound')
            helper.register_all()

            # Create custom IDL instance with event handler support
            idl = AgentOvnSbIdl(conn_string, helper)

            ovn_conn = connection.Connection(
                idl,
                timeout=timeout
            )
            ovn_conn.start()

            # Create and store the SB API implementation
            _OVN_SB_IDL = sb_impl_idl.OvnSbApiIdlImpl(ovn_conn)
            LOG.info("Connected to OVN Southbound database")

        except Exception:
            LOG.info("Unable to connect to OVN Southbound database at %s: "
                     "(OVN may not be configured)", conn_string,
                     exc_info=True)
            raise

    return _OVN_SB_IDL


def get_ovn_nb_event_idl():
    """Get OVN Northbound IDL connection for event watching only.

    This connection registers only the minimal set of tables needed for
    event watching, significantly reducing event notification overhead.
    Use this connection for registering RowEvent handlers.

    For queries and updates, use get_ovn_nb_idl() instead.

    :returns: OVN NB API instance (event-watching connection)
    """
    global _OVN_NB_EVENT_IDL

    if _OVN_NB_EVENT_IDL is None:
        try:
            # Get connection string from config (with fallback to [ovn])
            conn_string = _get_ovn_nb_connection()
            timeout = _get_ovn_ovsdb_timeout()
            LOG.debug("Connecting to OVN NB (event-only): %s", conn_string)

            # Configure SSL if using SSL connections
            _configure_ovn_ssl()

            # Create IDL connection with selective table registration
            helper = idlutils.get_schema_helper(conn_string,
                                                'OVN_Northbound')
            # Only register tables needed for event watching
            # This dramatically reduces event notification overhead
            helper.register_table('Logical_Switch_Port')

            # Create custom IDL instance with event handler support
            idl = AgentOvnNbIdl(conn_string, helper)

            ovn_conn = connection.Connection(
                idl,
                timeout=timeout
            )
            ovn_conn.start()

            # Create and store the NB API implementation
            _OVN_NB_EVENT_IDL = nb_impl_idl.OvnNbApiIdlImpl(ovn_conn)
            LOG.info("Connected to OVN Northbound database (event-only "
                     "connection with selective table registration)")

        except Exception:
            LOG.info("Unable to connect to OVN Northbound database at %s: "
                     "(OVN may not be configured)", conn_string,
                     exc_info=True)
            raise

    return _OVN_NB_EVENT_IDL
