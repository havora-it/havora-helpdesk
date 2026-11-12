# Einrichtung von Zammad ohne Handgriff (havora-helpdesk), als Rails-Runner:
#   bundle exec rails r /havora/setup.rb /havora-conf/setup.json [/havora-conf/sync.json]
#
# Läuft im Einmal-Container havora-helpdesk-init nach db:migrate, bei jedem
# Start (apply, Abgleich, Image-Update). Idempotent: legt nur an, was fehlt,
# und setzt Einstellungen auf den Sollwert der Antwortdatei.
#
# 1. Erste Installation: Seed (db/seeds.rb) ohne Abrufe nach außen. Die
#    Adapter für images.zammad.com, geo.zammad.com und Nominatim sind
#    während des Seeds abgeschaltet (die Settings dazu legt der Seed erst
#    an), danach stehen sie fest auf leer, bevor der Scheduler zum ersten
#    Mal läuft. Die Seed-Kundin „Nicole Braun“ und ihr Begrüßungsticket
#    werden gelöscht.
# 2. Einstellungen: Adresse, Name, Sprache, Zeitzone, keine Abrufe nach
#    außen, Anmeldung per OIDC (Authelia, öffentlicher Client mit PKCE),
#    keine Anmeldung mit AD-Passwort, Zeiterfassung, Formular, Portal.
# 3. Gruppen, Kalender, Benachrichtigungen per SMTP (smtp() des Moduls).
# 4. Aus dem Abgleich (sync.json, bin/sync als root): LDAP-Quelle zum
#    Samba-DC mit AD-Gruppe → Rolle, Mailkanal des Dienstpostfachs (IMAP
#    abholen, SMTP senden); danach LDAP-Import sofort.
#
# Ausgabe: eine JSON-Zeile mit dem Ergebnis (letzte Zeile auf stdout).
require 'json'

OUTBOUND_SETTINGS = %w[image_backend geo_ip_backend geo_location_backend geo_calendar_backend].freeze

# Aufruf: setup.rb [--no-seed] SETUP_JSON [SYNC_JSON]
#   --no-seed: nur Einstellungen (havora-helpdesk-config); ohne Seed
#   bricht der Lauf ab, statt neben havora-helpdesk-init zu seeden.
# Ergebnis zusätzlich nach /havora-state/setup-result.json (für bin/sync
# und bin/status), wenn das Verzeichnis eingehängt ist.
args = ARGV.dup
no_seed = args.delete('--no-seed')
spec = JSON.parse(File.read(args[0] || '/havora-conf/setup.json'))
sync_path = args[1] || '/havora-conf/sync.json'
sync = File.exist?(sync_path) && File.size(sync_path).positive? ? JSON.parse(File.read(sync_path)) : {}
result = { 'changed' => [], 'time' => Time.now.utc.iso8601 }

# Weicht der gespeicherte Wert vom Soll ab? Vergleicht nur die Schlüssel
# des Solls (Zammad ergänzt eigene, z. B. in Kanal-Optionen) und ohne
# Unterschied zwischen Symbol- und String-Schlüsseln bzw. Zahl und Text.
def differs?(current, wanted)
  case wanted
  when Hash
    return true if !current.respond_to?(:to_h)

    cur = current.to_h.transform_keys(&:to_s)
    wanted.any? { |k, v| differs?(cur[k.to_s], v) }
  when Array
    !current.is_a?(Array) || current.size != wanted.size || wanted.each_with_index.any? { |v, i| differs?(current[i], v) }
  else
    current.to_s != wanted.to_s
  end
end

def set(name, value, result)
  return if Setting.get(name) == value

  Setting.set(name, value)
  result['changed'] << name
end

# Während des Seeds: keine Adapter für Abrufe nach außen (Avatar per
# E-Mail-Adresse, GeoIP, Kalender, Geokodierung). Ab Ruby 3 wirkt prepend
# auch auf Klassen, die ApplicationLib schon eingebunden haben.
module HavoraNoOutbound
  def load_adapter_by_setting(setting)
    return nil if OUTBOUND_SETTINGS.include?(setting)

    super
  end
end
ApplicationLib::ClassMethods.prepend(HavoraNoOutbound)

UserInfo.current_user_id = 1

# --- 1. Seed ----------------------------------------------------------------
if User.any?
  # Update: wie zammad-init im Image
  Rails.cache.clear
  Locale.sync
  Translation.sync
elsif no_seed
  abort 'havora-helpdesk: Datenbank noch nicht eingerichtet (havora-helpdesk-init)'
else
  Rails.application.load_seed
  result['seeded'] = true
end
OUTBOUND_SETTINGS.each { |name| set(name, '', result) }

seed_customer = User.find_by(login: 'nicole.braun@zammad.org')
if seed_customer
  Ticket.where(customer_id: seed_customer.id).find_each(&:destroy!)
  # Ausstehende Jobs zur Seed-Kundin (Avatar u. a.) liefen sonst mit
  # DeserializationError in den Scheduler
  Delayed::Job.where('handler LIKE ?', "%gid://zammad/User/#{seed_customer.id}\n%").delete_all
  Delayed::Job.where('handler LIKE ?', "%gid://zammad/User/#{seed_customer.id}'%").delete_all
  seed_customer.destroy!
  result['changed'] << 'seed_customer'
end

# --- 2. Einstellungen -------------------------------------------------------
set('fqdn', spec['fqdn'], result)
set('http_type', 'https', result)
set('product_name', spec['product_name'], result)
set('organization', spec['organization'], result)
set('locale_default', spec['locale'], result)
set('timezone_default', spec['timezone'], result)
set('storage_provider', 'File', result)
set('es_url', '', result)
# Websocket-Server nur mit helpdesk.websocket; sonst AJAX-Long-Polling
# über Puma (spart den Websocket-Prozess, ~430 MB)
set('websocket_backend', spec['websocket'] ? 'websocket' : 'ajax', result)
set('monitoring_token', spec['monitoring_token'], result)
set('system_init_done', true, result)
# Keine Mails per sendmail, keine Abrufe für Firmenlogos und keine
# Anreicherung über Clearbit
set('clearbit_integration', false, result)
set('ui_desktop_beta_switch', false, result)

# Anmeldung: Agenten und Admins nur über Authelia (OIDC, öffentlicher
# Client mit PKCE). Konten legt nur der LDAP-Abgleich an; die OIDC-Anmeldung
# verknüpft über die Mailadresse.
oidc = spec['oidc']
set('auth_openid_connect', true, result)
set('auth_openid_connect_credentials', {
      'display_name' => oidc['display_name'],
      'identifier'   => oidc['identifier'],
      'issuer'       => oidc['issuer'],
      'uid_field'    => 'preferred_username',
      'scope'        => 'openid email profile',
      'pkce'         => true,
    }, result)
set('auth_third_party_auto_link_at_inital_login', true, result)
set('auth_third_party_no_create_user', true, result)
# Kein Anmelden mit dem AD-Passwort an Authelia (und dessen zweitem Faktor)
# vorbei: Backend „LDAP“ leer (Auth::Backend überspringt leere Einträge)
set('auth_ldap', {}, result)
set('api_password_access', false, result)
set('api_token_access', true, result)

portal = spec['portal']
# Kundenportal: Kunden mit eigenem Zammad-Konto (Passwort), optional mit
# Selbstregistrierung. Ohne Portal kein Passwort-Login in der Oberfläche
set('user_show_password_login', portal['enabled'], result)
set('user_create_account', portal['enabled'] && portal['signup'], result)
set('user_lost_password', portal['enabled'], result)
set('customer_ticket_create', portal['enabled'], result)

# Zeiterfassung (Thorsten: eingeschaltet), Einheit und Tätigkeiten
time = spec['time_accounting']
set('time_accounting', time['enabled'], result)
set('time_accounting_unit', time['unit'], result)
set('time_accounting_types', time['types'].any?, result)
time['types'].each do |name|
  next if Ticket::TimeAccounting::Type.exists?(name: name)

  Ticket::TimeAccounting::Type.create!(name: name, active: true)
  result['changed'] << "time_accounting_type:#{name}"
end

# --- 3. Gruppen, Kalender, Benachrichtigungen --------------------------------
groups = spec['groups'].map do |name|
  Group.find_by(name: name) || Group.create!(name: name, active: true).tap { result['changed'] << "group:#{name}" }
end
# Die Rolle Agent bekommt vollen Zugriff auf alle Gruppen des Moduls; wer
# Agent ist, bestimmt die AD-Gruppe (LDAP-Abgleich)
agent = Role.find_by(name: 'Agent')
access = agent.group_names_access_map
wanted = access.merge(spec['groups'].to_h { |name| [name, ['full']] })
if access != wanted
  agent.group_names_access_map = wanted
  agent.save!
  result['changed'] << 'role_agent_groups'
end

# Kundenportal: Kunden legen Tickets in den Gruppen des Moduls an
set('customer_ticket_create_group_ids', groups.map(&:id), result) if portal['enabled']

form = spec['form']
set('form_ticket_create', form['enabled'], result)
set('form_ticket_create_group_id', groups.first.id, result)

cal = spec['calendar']
if !Calendar.exists?
  Calendar.create!(name: cal['name'], timezone: cal['timezone'], default: true,
                   business_hours: cal['business_hours'], ical_url: '', public_holidays: {})
  result['changed'] << 'calendar'
end

# Benachrichtigungen an Agenten über smtp() des Moduls (Konto
# havora-smtp-helpdesk in Stalwart bzw. Relay); ohne Relay keine Mails
notification = spec['notification']
channel = Channel.where(area: 'Email::Notification').order(:id).to_a
if notification
  outbound = { 'adapter' => 'smtp', 'options' => notification['smtp'] }
  set('notification_sender', notification['sender'], result)
  smtp_channel = channel.find { |c| c.options.dig('outbound', 'adapter') == 'smtp' } || channel.first
  if differs?(smtp_channel.options['outbound'], outbound) || !smtp_channel.active
    smtp_channel.options = { 'outbound' => outbound }
    smtp_channel.active = true
    smtp_channel.save!
    result['changed'] << 'notification_channel'
  end
  channel.each { |c| c.update!(active: false) if c != smtp_channel && c.active }
else
  channel.each { |c| c.update!(active: false) if c.active }
end

# --- 4. Aus dem Abgleich: LDAP und Mailkanal ----------------------------------
ldap = spec['ldap']
group_dns = sync['group_dns'] || {}
if ldap && group_dns.any?
  admin_role = Role.find_by(name: 'Admin')
  map = {}
  ldap['agent_groups'].each do |name|
    dn = group_dns[name] or next
    map[dn.downcase] = [agent.id.to_s]
  end
  ldap['admin_groups'].each do |name|
    dn = group_dns[name] or next
    map[dn.downcase] = [admin_role.id.to_s, agent.id.to_s]
  end
  members = map.keys.map { |dn| "(memberOf:1.2.840.113556.1.4.1941:=#{Net::LDAP::Filter.escape(dn)})" }
  user_filter = "(&(objectClass=user)(objectCategory=person)(!(userAccountControl:1.2.840.113556.1.4.803:=2))(|#{members.join}))"
  prefs = {
    'host'                 => ldap['host'],
    'port'                 => ldap['port'],
    'ssl'                  => 'ssl',
    'ssl_verify'           => true,
    'bind_user'            => ldap['bind_dn'],
    'bind_pw'              => ldap['bind_pw'],
    'base_dn'              => ldap['base_dn'],
    'user_filter'          => user_filter,
    'user_uid'             => 'samaccountname',
    'user_attributes'      => { 'samaccountname' => 'login', 'givenname' => 'firstname',
                                'sn' => 'lastname', 'mail' => 'email' },
    'group_filter'         => '(objectClass=group)',
    'group_uid'            => 'dn',
    'group_role_map'       => map,
    # Je Gruppen-DN: Mitglieder verschachtelter Gruppen mitnehmen
    # (Ldap::Group erwartet einen Hash, kein true)
    'group_role_recursive' => map.keys.to_h { |dn| [dn, true] },
    'unassigned_users'     => 'skip_sync',
  }
  source = LdapSource.find_by(name: 'Havora AD') || LdapSource.new(name: 'Havora AD')
  if source.new_record? || differs?(source.preferences, prefs) || !source.active
    source.preferences = prefs
    source.active = true
    source.save!
    result['changed'] << 'ldap_source'
  end
  set('ldap_integration', true, result)
  # Sofort abgleichen statt erst mit dem stündlichen Import des Schedulers
  if sync['ldap_import'] != false
    ImportJob.where(name: 'Import::Ldap', finished_at: nil).where('created_at < ?', 1.hour.ago).destroy_all
    job = ImportJob.create!(name: 'Import::Ldap')
    job.start
    job.reload
    result['ldap_import'] = job.result.to_h.slice('error', 'info').merge('finished' => job.finished_at.present?)
  end
end

mailbox = sync['mailbox']
if mailbox
  group = groups.first
  options = {
    'inbound'  => { 'adapter' => 'imap',
                    'options' => { 'host' => mailbox['imap_host'], 'port' => mailbox['imap_port'], 'ssl' => 'ssl',
                                   'ssl_verify' => true, 'user' => mailbox['address'], 'password' => mailbox['password'],
                                   'folder' => 'INBOX', 'keep_on_server' => false } },
    'outbound' => { 'adapter' => 'smtp',
                    'options' => { 'host' => mailbox['smtp_host'], 'port' => mailbox['smtp_port'],
                                   'enable_starttls_auto' => true, 'ssl_verify' => true,
                                   'user' => mailbox['address'], 'password' => mailbox['password'] } },
  }
  ch = Channel.where(area: 'Email::Account').find { |c| c.options.dig('inbound', 'options', 'user') == mailbox['address'] }
  if ch.nil?
    ch = Channel.create!(area: 'Email::Account', group_id: group.id, options: options, active: true)
    result['changed'] << 'mail_channel'
  elsif differs?(ch.options, options) || !ch.active
    ch.options = options
    ch.active = true
    ch.save!
    result['changed'] << 'mail_channel'
  end
  address = EmailAddress.find_by(email: mailbox['address']) ||
            EmailAddress.create!(name: mailbox['name'], email: mailbox['address'], channel_id: ch.id, active: true)
  if address.channel_id != ch.id || address.name != mailbox['name'] || !address.active
    address.update!(channel_id: ch.id, name: mailbox['name'], active: true)
    result['changed'] << 'email_address'
  end
  groups.each do |g|
    next if g.email_address_id == address.id

    g.update!(email_address_id: address.id)
    result['changed'] << "group_address:#{g.name}"
  end
end

result['outbound'] = OUTBOUND_SETTINGS.to_h { |name| [name, Setting.get(name)] }
puts JSON.generate(result)
if File.directory?('/havora-state')
  File.write('/havora-state/setup-result.json.tmp', JSON.generate(result))
  File.rename('/havora-state/setup-result.json.tmp', '/havora-state/setup-result.json')
end
