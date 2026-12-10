/* Formulaire de dechiffrement : toute la verification est faite par le serveur.
   Ce fichier ne contient ni texte chiffre, ni cle, ni empreinte. */
(function () {
    'use strict';

    function fmtRetry(iso) {
        var d = new Date(iso);
        if (isNaN(d)) return 'minuit (heure de Bruxelles)';
        var opts = { timeZone: 'Europe/Brussels' };
        var day = d.toLocaleDateString('fr-BE', Object.assign({ weekday: 'long', day: 'numeric', month: 'long' }, opts));
        var time = d.toLocaleTimeString('fr-BE', Object.assign({ hour: '2-digit', minute: '2-digit' }, opts));
        return day + ' à ' + time + ' (heure de Bruxelles)';
    }

    function newId() {
        var b = new Uint8Array(16);
        crypto.getRandomValues(b);
        return btoa(String.fromCharCode.apply(null, b)).replace(/\+/g, '-').replace(/\//g, '_').replace(/=+$/, '');
    }

    function init(box) {
        var slug = box.getAttribute('data-enigme');
        var api = (box.getAttribute('data-api') || '/jeansimon/enigme/') + encodeURIComponent(slug) + '/';
        var input = box.querySelector('input');
        var button = box.querySelector('button');
        var info = box.querySelector('.enigme-info');
        var out = box.querySelector('.enigme-out');
        var busy = false;
        var pending = null; // { guess, id } : renvoye tel quel apres une erreur reseau

        function setInfo(text) { info.textContent = text; }
        function lock(disabled) { input.disabled = disabled; button.disabled = disabled; }

        function render(st, note) {
            if (st.status === 'solved') {
                box.classList.add('solved');
                lock(true);
                setInfo('Bravo ! Message déchiffré :');
                out.textContent = (st.message || '').replace(/\s+$/, '');
                out.hidden = false;
                return;
            }
            var limit = '3 essais par jour sur ce navigateur.';
            if (st.status === 'locked') {
                lock(true);
                setInfo((note ? note + ' ' : '') + 'Plus d\'essai aujourd\'hui. Vous pourrez réessayer le ' + fmtRetry(st.retry_at) + '. ' + limit);
            } else if (st.status === 'ip_limited') {
                lock(true);
                setInfo((note ? note + ' ' : '') + 'Trop de propositions depuis ce réseau aujourd\'hui. Réessayez le ' + fmtRetry(st.retry_at) + '.');
            } else if (st.status === 'open') {
                lock(false);
                var r = st.remaining;
                setInfo((note ? note + ' ' : '') + r + (r > 1 ? ' essais restants' : ' essai restant') + ' aujourd\'hui. ' + limit);
            } else {
                lock(true);
                setInfo('Le déchiffrement est momentanément indisponible.');
            }
        }

        function call(method, path, body) {
            return fetch(api + path, {
                method: method,
                credentials: 'same-origin',
                cache: 'no-store',
                headers: body ? { 'Content-Type': 'application/json' } : {},
                body: body ? JSON.stringify(body) : undefined
            }).then(function (res) {
                return res.json().catch(function () { return {}; }).then(function (data) {
                    return { code: res.status, data: data };
                });
            });
        }

        function refresh(note) {
            return call('GET', 'state').then(function (r) { render(r.data, note); })
                .catch(function () { setInfo('Impossible de joindre le serveur. Rechargez la page.'); });
        }

        function submit() {
            if (busy) return;                       // double-clic : une seule requete
            var guess = input.value;
            if (!guess.trim()) { setInfo('Entrez une phrase secrète (aucun essai décompté).'); input.focus(); return; }
            if (!pending || pending.guess !== guess) pending = { guess: guess, id: newId() };
            busy = true;
            lock(true);
            setInfo('Vérification…');
            call('POST', 'submit', { guess: guess, submission_id: pending.id }).then(function (r) {
                busy = false;
                var d = r.data || {};
                if (r.code === 409) { setTimeout(function () { refresh(); }, 1500); return; }
                if (r.code >= 500 || d.status === 'error') {
                    lock(false);
                    setInfo('Erreur du serveur : essai non décompté. Réessayez.');
                    return;                         // on garde l'identifiant pour le renvoi
                }
                pending = null;
                if (d.error === 'empty') { render(d, 'Entrez une phrase secrète (aucun essai décompté).'); return; }
                var note = d.result === 'wrong' ? 'Ce n\'est pas la bonne phrase.' : '';
                render(d, note);
                if (d.status === 'open') { input.select(); input.focus(); }
            }).catch(function () {
                busy = false;
                lock(false);
                setInfo('Connexion perdue : essai non décompté. Réessayez.');
            });
        }

        button.addEventListener('click', submit);
        input.addEventListener('keydown', function (e) {
            if (e.key === 'Enter') { e.preventDefault(); submit(); }
        });
        lock(true);
        refresh();
    }

    document.addEventListener('DOMContentLoaded', function () {
        var boxes = document.querySelectorAll('.enigme[data-enigme]');
        for (var i = 0; i < boxes.length; i++) init(boxes[i]);
    });
})();
