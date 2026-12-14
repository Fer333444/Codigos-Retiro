(() => {
    'use strict';

    const abrir = document.getElementById('abrir');
    const cerrar = document.getElementById('cerrar');
    const fondo = document.getElementById('fondo');
    function menu(visible) {
        document.body.classList.toggle('menu-abierto', visible);
        abrir.setAttribute('aria-expanded', String(visible));
        fondo.hidden = !visible;
        document.querySelector('header').inert = visible;
        document.querySelector('main').inert = visible;
        (visible ? cerrar : abrir).focus();
    }
    abrir.addEventListener('click', () => menu(true));
    cerrar.addEventListener('click', () => menu(false));
    fondo.addEventListener('click', () => menu(false));
    document.addEventListener('keydown', e => {
        if (e.key === 'Escape' && !fondo.hidden) menu(false);
    });
    matchMedia('(max-width: 760px)').addEventListener('change', () => {
        if (!fondo.hidden) menu(false);
    });

    const aviso = document.getElementById('aviso');
    let tarjetas = document.getElementById('tarjetas');
    let cierre = 0;
    let temporizador;
    let consulta;

    // La hora procede del servidor de Ecuador, aunque el dispositivo esté en otra zona.
    function programarCierre(recibido) {
        clearTimeout(temporizador);
        cierre = recibido + Number(tarjetas.dataset.cierre);
        temporizador = setTimeout(actualizar, Math.max(0, cierre - Date.now()));
    }

    function reiniciarVista() {
        // Ocultar el día anterior incluso si la conexión se pierde a medianoche.
        cierre = 0;
        clearTimeout(temporizador);
        consulta?.abort();
        for (const tarjeta of tarjetas.querySelectorAll('details')) {
            tarjeta.open = false;
            tarjeta.querySelector('.cantidad').textContent = '0 códigos';
            tarjeta.querySelector('.total').textContent = '$0.00';
            const mensaje = document.createElement('p');
            mensaje.className = 'vacio';
            mensaje.textContent = 'Sin retiros completados hoy.';
            tarjeta.querySelector('.detalle').replaceChildren(mensaje);
        }
    }

    function mostrar(nuevas) {
        const activas = new Map();
        const seleccion = document.activeElement.closest('details');
        if (tarjetas.dataset.dia === nuevas.dataset.dia) {
            for (const tarjeta of tarjetas.querySelectorAll('details')) {
                activas.set(tarjeta.dataset.cuenta, tarjeta.open);
            }
        }
        let reenfocar;
        for (const tarjeta of nuevas.querySelectorAll('details')) {
            const cuenta = tarjeta.dataset.cuenta;
            if (activas.has(cuenta)) tarjeta.open = activas.get(cuenta);
            if (seleccion?.dataset.cuenta === cuenta) reenfocar = tarjeta.querySelector('summary');
        }
        tarjetas.dataset.cierre = nuevas.dataset.cierre;
        if (tarjetas.isEqualNode(nuevas)) return;
        tarjetas.replaceWith(nuevas);
        tarjetas = nuevas;
        reenfocar?.focus({preventScroll: true});
    }

    async function actualizar() {
        if (cierre && Date.now() >= cierre) reiniciarVista();
        if (document.hidden || (consulta && !consulta.signal.aborted)) return;
        const peticion = new AbortController();
        consulta = peticion;
        const limite = setTimeout(() => peticion.abort(), 15000);
        try {
            const respuesta = await fetch(location.pathname + '?parcial=1', {
                cache: 'no-store', signal: peticion.signal
            });
            const recibido = Date.now();
            if (respuesta.status === 403 || respuesta.status === 401 || respuesta.redirected) {
                tarjetas.replaceChildren();
                clearTimeout(temporizador);
                clearInterval(refresco);
                aviso.textContent = 'Acceso no disponible. Vuelve a iniciar sesión.';
                aviso.hidden = false;
                return;
            }
            if (!respuesta.ok) throw new Error();
            const pagina = new DOMParser().parseFromString(await respuesta.text(), 'text/html');
            const nuevas = pagina.getElementById('tarjetas');
            if (consulta !== peticion || peticion.signal.aborted) return;
            if (!nuevas || !nuevas.dataset.dia || !Number.isFinite(Number(nuevas.dataset.cierre))) {
                throw new Error();
            }
            // Una consulta iniciada antes del cierre puede llegar al empezar el día siguiente.
            if ((!cierre && nuevas.dataset.dia <= tarjetas.dataset.dia) ||
                Number(nuevas.dataset.cierre) <= Date.now() - recibido) {
                reiniciarVista();
                temporizador = setTimeout(actualizar, 1000);
                return;
            }
            mostrar(nuevas);
            programarCierre(recibido);
            aviso.hidden = true;
        } catch {
            if (consulta !== peticion) return;
            aviso.textContent = 'No se pudo actualizar. Se reintentará automáticamente.';
            aviso.hidden = false;
        } finally {
            clearTimeout(limite);
            if (consulta === peticion) consulta = null;
        }
    }

    const refresco = setInterval(actualizar, 30000);
    programarCierre(Date.now());
    document.addEventListener('visibilitychange', actualizar);
    window.addEventListener('online', actualizar);
    window.addEventListener('pageshow', e => { if (e.persisted) actualizar(); });
})();
