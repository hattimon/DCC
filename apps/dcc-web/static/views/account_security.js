import{html,t,getLanguage}from'../i18n.js';
import{api,state,post}from'../api.js';
import{esc,field,textarea,button,openDialog,notice,notify,copyText}from'../ui.js';
import{accountFields,download,guarded,workspaceConsent}from'./profile_tools.js';
import{mountRemoteAccess}from'./remote_access.js';
import{mountDockerHealth}from'./docker_health.js';

export async function accountSecurity(root,ctx){
 const [mfa,email]=await Promise.all([api('account/2fa'),api('account/recovery-email')]);if(!ctx.valid())return;
 const appearance=root.querySelector('#settings-form'),account=appearance.nextElementSibling;
 appearance.id='settings-form';appearance.dataset.settingsPanel='appearance';account.dataset.settingsPanel='security';
 const tabs=document.createElement('div');tabs.className='toolbar settings-tabs';tabs.setAttribute('role','tablist');
 tabs.innerHTML=html`<button role="tab" aria-selected="true" data-settings-tab="appearance">Wygląd i dźwięki</button><button role="tab" aria-selected="false" data-settings-tab="security">Administracja i bezpieczeństwo</button>`;
 appearance.before(tabs);account.hidden=true;
 tabs.querySelectorAll('[data-settings-tab]').forEach(b=>b.onclick=()=>{for(const panel of root.querySelectorAll('[data-settings-panel]'))panel.hidden=panel.dataset.settingsPanel!==b.dataset.settingsTab;tabs.querySelectorAll('button').forEach(el=>el.setAttribute('aria-selected',String(el===b)));});
 account.querySelector('h2')?.remove();
 const identityNodes=Array.from(account.childNodes);
 account.className='security-settings';
 account.innerHTML=html`<div class="notice security-intro">${esc(t(state.user.role==='admin'?'Adres IP, domenę i szyfrowanie ustawisz w sekcji „Dostęp do panelu i HTTPS (TLS)”. Uwierzytelnianie i odzyskiwanie konta mają osobne sekcje poniżej.':'Ustaw logowanie dwuetapowe i sposób odzyskania konta w sekcjach poniżej.'))}</div>
 ${state.user.role==='admin'?html`<details class="panel security-group" data-security-group="access"><summary><span><strong>Dostęp do panelu i HTTPS (TLS)</strong><small>Lokalny adres IP, domena publiczna, szyfrowanie i certyfikat.</small></span></summary><div class="security-group-body stack">${notice('Najpierw wybierz „Adresy panelu”, aby zapisać lokalny adres IP lub domenę. W „HTTPS i certyfikaty” włącz szyfrowanie i znajdź dokładny adres panelu oraz certyfikat CA.')}<div class="toolbar">${button('Adresy panelu — IP i domeny','admin-domains')}${button('HTTPS i certyfikaty','admin-https','primary')}</div></div></details>`:''}
 <details class="panel security-group" data-security-group="login"><summary><span><strong>Logowanie i uwierzytelnianie 2FA</strong><small>${esc(t(mfa.enabled?'2FA jest włączone':'2FA jest wyłączone'))}</small></span></summary><div class="security-group-body stack">${notice('Obsługiwane są aplikacje TOTP, np. Google Authenticator oraz aplikacje uwierzytelniające na iPhone. Kody odzyskiwania są jednorazowe.')}<div>${button(mfa.enabled?'Wyłącz 2FA':'Włącz 2FA','account-2fa')}</div></div></details>
 <details class="panel security-group" data-security-group="recovery"><summary><span><strong>Odzyskiwanie dostępu</strong><small>${esc(email.email||t('Brak zweryfikowanego adresu email'))}</small></span></summary><div class="security-group-body stack">${notice(email.smtp_configured?'Reset 2FA przez email wymaga wcześniej zweryfikowanego adresu i hasła konta.':'Najpierw skonfiguruj SMTP z TLS. Bez emaila możesz użyć jednorazowego kodu odzyskiwania.')}<div>${button('Zweryfikuj adres email','verify-email')}</div></div></details>
 ${state.user.role==='admin'?html`<details class="panel security-group" data-security-group="smtp"><summary><span><strong>Poczta odzyskiwania — SMTP</strong><small>Serwer poczty, szyfrowanie TLS i test wysyłania kodów odzyskiwania.</small></span></summary><div class="security-group-body stack">${notice('Skonfiguruj serwer poczty i wyślij wiadomość testową. Następnie zweryfikuj adres odbiorcy w sekcji „Odzyskiwanie dostępu”.')}<div>${button('Konfiguruj pocztę odzyskiwania','admin-smtp')}</div></div></details>
 <details class="panel security-group" data-security-group="docker-health"><summary><span><strong>Stan Dockera — konflikty i automatyczna naprawa</strong><small>Konflikty sieci, portów i projektów Compose na hoście wybranego profilu.</small></span></summary><div class="security-group-body"><div id="docker-health"></div></div></details>`:''}`;
 const health=account.querySelector('[data-security-group=docker-health]');
 health?.addEventListener('toggle',()=>{if(health.open&&!health.dataset.loaded){health.dataset.loaded='true';mountDockerHealth(health.querySelector('#docker-health'),ctx);}});
 if(health&&location.hash==='#settings/docker-health'){tabs.querySelector('[data-settings-tab=security]').click();health.open=true;}
 const identity=document.createElement('details');identity.className='panel security-group';identity.dataset.securityGroup='identity';
 identity.innerHTML=html`<summary><span><strong>Konto i użytkownicy</strong><small>Hasło konta oraz role i uprawnienia użytkowników panelu.</small></span></summary>`;
 const identityBody=document.createElement('div');identityBody.className='security-group-body stack';identityBody.append(...identityNodes);identity.append(identityBody);account.append(identity);
 root.querySelector('#account-2fa').onclick=guarded(async()=>{
  if(mfa.enabled){await openDialog('Wyłącz 2FA',html`<div class="stack">${accountFields()}${notice('Pozostałe sesje zostaną wylogowane.','warning')}</div>`,{submit:'Wyłącz 2FA',danger:true,onSubmit:async f=>{await post('account/2fa/disable',Object.fromEntries(f));ctx.reload();}});return;}
  const setup=await openDialog('Włącz 2FA',html`${field('Obecne hasło','current_password','',{type:'password',required:true})}${notice('Przygotuj aplikację uwierzytelniającą. Sekretny klucz zobaczysz tylko podczas konfiguracji.')}`,{submit:'Dalej',onSubmit:async f=>{const password=f.get('current_password');return{password,...await post('account/2fa/setup',{current_password:password})};}});
  if(!setup)return;
  const enabled=await openDialog('Dodaj konto w aplikacji TOTP',html`<div class="stack">${notice('Wybierz ręczne dodanie konta w aplikacji: DCC Web, klucz poniżej, typ czasowy TOTP, 6 cyfr, 30 sekund.')}<code class="selectable">${esc(setup.secret)}</code><button type="button" data-copy-secret>Kopiuj klucz</button><details><summary>Adres otpauth</summary><code class="wrap">${esc(setup.uri)}</code></details>${field('Kod z aplikacji','otp','',{required:true,placeholder:'123456'})}</div>`,{submit:'Włącz 2FA',onReady:form=>form.querySelector('[data-copy-secret]').onclick=()=>copyText(setup.secret),onSubmit:f=>post('account/2fa/enable',{current_password:setup.password,otp:f.get('otp')})});
  if(!enabled)return;
  await openDialog('Zapisz kody odzyskiwania',html`<div class="stack">${notice('Zapisz te kody w bezpiecznym miejscu poza DCC Web. Każdy działa jeden raz. Nie zostaną pokazane ponownie.','warning')}${textarea('Kody odzyskiwania','codes',enabled.recovery_codes.join('\n'))}<div class="toolbar"><button type="button" data-copy-codes>Kopiuj</button><button type="button" data-save-codes>Pobierz</button></div></div>`,{onReady:form=>{form.elements.codes.readOnly=true;form.querySelector('[data-copy-codes]').onclick=()=>copyText(enabled.recovery_codes.join('\n'));form.querySelector('[data-save-codes]').onclick=()=>download(enabled.recovery_codes.join('\n'),'dcc-web-recovery-codes.txt');}});ctx.reload();
 });
 root.querySelector('#verify-email').onclick=guarded(async()=>{
  if(!email.smtp_configured)throw Error(t('Najpierw skonfiguruj SMTP z TLS.'));
  const sent=await openDialog('Zweryfikuj adres email',html`<div class="stack">${field('Email odzyskiwania','email',email.email||'',{type:'email',required:true})}${accountFields()}</div>`,{submit:'Wyślij kod',onSubmit:f=>post('account/recovery-email/request',Object.fromEntries(f))});if(!sent)return;
  await openDialog('Potwierdź adres email',field('Kod z wiadomości email','code','',{required:true}),{submit:'Zweryfikuj',onSubmit:async f=>{await post('account/recovery-email/verify',Object.fromEntries(f));notify('Adres email został zweryfikowany');ctx.reload();}});
 });
 root.querySelector('#admin-smtp')?.addEventListener('click',guarded(async()=>{
  const saved=await api('admin/smtp');await openDialog('Poczta odzyskiwania — SMTP',html`<div class="stack"><div class="form-grid">${field('Serwer SMTP','host',saved.host||'',{required:true})}${field('Port SMTP','port',saved.port||587,{type:'number',required:true})}${field('Adres nadawcy','sender',saved.sender||'',{type:'email',required:true})}${field('Użytkownik SMTP','username',saved.username||'')}${field('Hasło SMTP — puste zachowuje obecne','password','',{type:'password'})}${field('Adres odbiorcy testowego','test_recipient',email.email||'',{type:'email',required:true})}</div><label class="check"><input name="implicit_tls" type="checkbox" ${saved.implicit_tls?'checked':''}>TLS od początku (zwykle port 465)</label>${notice('Bez zaznaczenia: wymagane STARTTLS. Certyfikat jest weryfikowany. Dane SMTP są szyfrowane. Test wysyła neutralną wiadomość i nie zapisuje ustawień.')}<div data-smtp-status role="status" aria-live="polite"></div><button type="button" class="small" data-smtp-test>Wyślij wiadomość testową</button><div class="form-grid">${accountFields()}</div></div>`,{onReady:form=>{form.querySelector('[data-smtp-test]').onclick=async event=>{const button=event.currentTarget,status=form.querySelector('[data-smtp-status]');button.disabled=true;status.textContent=t('Wysyłanie testowego emaila…');try{const values=Object.fromEntries(new FormData(form));values.implicit_tls=form.elements.implicit_tls.checked;await post('admin/smtp/test',values);status.textContent=t('Testowy email został wysłany.');}catch(error){status.textContent=t(error.message);}finally{button.disabled=false;}};},onSubmit:f=>api('admin/smtp',{method:'PUT',data:{...Object.fromEntries(f),implicit_tls:f.has('implicit_tls')}})});
 }));
 root.querySelector('#admin-domains')?.addEventListener('click',guarded(()=>domainDialog()));
 root.querySelector('#admin-https')?.addEventListener('click',guarded(async()=>httpsDialog(await api('admin/domains'))));
 const access=account.querySelector('[data-security-group=access]');
 if(access){
  const setting=await api('admin/panels');if(!ctx.valid())return;
  const options=document.createElement('section');options.className='stack';
  options.innerHTML=html`<label class="check"><input id="auto-panel-proxy" type="checkbox" ${setting.enabled?'checked':''}>Automatycznie otwieraj panele zdalne przez DCC Web</label>${notice('Przy publicznym wejściu panele otwierają się przez sesję DCC. Lokalne linki i kopiowane adresy pozostają bezpośrednie. Panel zachowuje własne logowanie.')}`;
  access.querySelector('.security-group-body').append(options);
  options.querySelector('input').onchange=async event=>{const checkbox=event.target;checkbox.disabled=true;try{await api('admin/panels',{method:'PUT',data:{enabled:checkbox.checked}});notify('Ustawienia zapisane');}catch(error){checkbox.checked=!checkbox.checked;notify(error.message,'error');}finally{checkbox.disabled=false;}};
  const remote=document.createElement('section');remote.id='remote-access';remote.className='stack';
  access.querySelector('.security-group-body').append(remote);
  access.addEventListener('toggle',()=>{if(access.open&&!remote.dataset.loaded){remote.dataset.loaded='true';mountRemoteAccess(root,ctx);}});
  if(location.hash==='#settings/remote-access'){
   tabs.querySelector('[data-settings-tab=security]').click();
   access.open=true;
  }
 }
}

async function domainDialog(){
 const saved=await api('admin/domains');
 const choice=await openDialog('Adresy panelu — IP i domeny',html`<div class="stack"><h3>Domena lokalna</h3>${field('Nazwa lub prywatny adres IP w sieci lokalnej','local',saved.local||'',{placeholder:'192.168.0.222 lub dcc.home.arpa'})}${notice('Możesz podać prywatny adres IP, np. 192.168.0.222, albo nazwę z DNS/hosts. Lokalne HTTPS używa własnego CA; po instalacji pobierz certyfikat i zaufaj mu na urządzeniach. HTTP na dotychczasowym porcie localhost pozostaje dostępne.')}<details><summary>${esc(t('Dostęp publiczny — domena'))}</summary><div class="stack">${field('Twoja domena publiczna','public',saved.public||'',{placeholder:'dcc.example.com'})}${notice('Publiczny DNS musi wskazywać hosta. Rozszerzenie Caddy może uzyskać zaufany certyfikat HTTPS na portach 80/443. Wymaga publicznej osiągalności hosta. Przy CGNAT użyj własnego tunelu lub VPN i reverse proxy. Włącz silne hasło i 2FA przed publikacją.','warning')}</div></details><div class="form-grid">${accountFields()}</div></div>`,{submit:'Zapisz adresy i przejdź do HTTPS',onSubmit:f=>api('admin/domains',{method:'PUT',data:Object.fromEntries(f)})});
 if(choice)await httpsDialog(choice);
}

async function httpsDialog(choice){
 const https=await api('admin/https/status');
 const localHost=choice.local||'127.0.0.1';
 const localUrlHost=localHost.includes(':')&&!localHost.startsWith('[')?`[${localHost}]`:localHost;
 const localUrl=`https://${localUrlHost}:${https.local_port}`;
 await openDialog('HTTPS (TLS) i certyfikaty',html`<div class="stack"><h3>HTTPS w sieci lokalnej</h3><a data-local-https-url ${https.local_enabled?'':'hidden'} href="${esc(localUrl)}" target="_blank" rel="noopener">${esc(localUrl)}</a>${notice('Działa bez publicznej domeny. Panel wybierze wolny port od 9443 wzwyż i przypisze go tylko do wybranego prywatnego adresu hosta. Pobierz lokalny certyfikat CA, zaufaj mu na swoich urządzeniach i otwórz wyświetlony adres HTTPS. Numer portu jest częścią adresu i pozostaje zapisany.')}<div class="toolbar"><button type="button" data-proxy="install-local">${https.local_enabled?'Zastosuj ustawienia lokalnego HTTPS':'Włącz lokalne HTTPS'}</button><a data-local-ca-link class="button" href="/api/admin/https/ca"${https.local_enabled?'':' hidden'}>Pobierz lokalny certyfikat CA</a></div><h3>HTTPS publiczne</h3>${choice.public?html`<a href="https://${esc(choice.public)}" target="_blank" rel="noopener">https://${esc(choice.public)}</a>`:notice('Opcjonalne. Ustaw domenę publiczną, DNS i osiągalność portów 80/443, jeśli zechcesz wystawić panel z Internetu.')}<div class="toolbar">${choice.public?html`<button type="button" data-proxy="install-public">${https.public_enabled?'Zastosuj ustawienia publicznego HTTPS':'Włącz publiczne HTTPS'}</button><button type="button" data-verify-https>Sprawdź HTTPS</button>`:''}${https.local_enabled||https.public_enabled?html`<button type="button" data-proxy="stop">Wyłącz HTTPS</button><button type="button" data-proxy="start">Włącz zapisane tryby HTTPS</button><button type="button" data-proxy="remove">Usuń rozszerzenie HTTPS</button>`:''}</div><p data-https-status aria-live="polite"></p><a href="/docs/security?lang=${getLanguage()}" target="_blank" rel="noopener">Dokumentacja</a></div>`,{onReady:form=>{
  form.querySelector('[data-verify-https]')?.addEventListener('click',async()=>{const el=form.querySelector('[data-https-status]');el.textContent=t('Sprawdzanie połączenia…');try{await post('admin/domains/verify',{});el.textContent=t('HTTPS działa poprawnie');}catch(e){el.textContent=e.message;}});
  form.querySelectorAll('[data-proxy]').forEach(b=>b.onclick=async()=>{const action=b.dataset.proxy;const result=await proxyOperation(action);if(result?.url){const link=form.querySelector('[data-local-https-url]');link.href=result.url;link.textContent=result.url;link.hidden=false;form.querySelector('[data-local-ca-link]').hidden=false;form.querySelector('[data-https-status]').textContent=t('HTTPS zostało skonfigurowane. Otwórz podany adres i pobierz lokalny certyfikat CA.');}});
 }});
}
async function proxyOperation(action){
 const local=action==='install-local';
 const credentials=await openDialog('Potwierdź operację HTTPS',html`<div class="stack">${accountFields()}${notice(local?'Lokalne HTTPS utworzy lub zaktualizuje usługę Caddy, wybierze wolny port od 9443 wzwyż i zachowa wolumen danych oraz certyfikat CA.':'Operacja może zająć porty 80/443 i/lub port lokalnego HTTPS. Zatrzymanie wyłącza aktywne tryby, a usunięcie zachowuje wolumeny certyfikatów.','warning')}</div>`,{onSubmit:async f=>{const data=Object.fromEntries(f);return{data,plan:await post('admin/domains/proxy/'+action,{...data,preview:true})};}});
 if(!credentials)return;
 const approval=await workspaceConsent('panel.proxy',credentials.plan.target,'Potwierdzam zmianę konfiguracji HTTPS.',html`<p>${esc(credentials.plan.domain||'127.0.0.1')} · ${esc(action)}</p>`);
 if(approval){try{const result=await post('admin/domains/proxy/'+action,{...credentials.data,...approval});notify(result.url?`HTTPS: ${result.url}`:'Operacja zakończona');return result;}catch(e){notify(e.message,'error');}}
}
