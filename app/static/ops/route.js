(() => {
    const map = document.querySelector('#route-map');
    const rider = document.querySelector('#route-rider');
    const motionButton = document.querySelector('#route-motion');
    const context = map.getContext('2d');
    if (!context) return;

    // All positions share the map's coordinate space, including the animated courier.
    const width = 700;
    const height = 320;
    const route = [[105, 243], [165, 243], [224, 201], [324, 201], [382, 155], [464, 155], [523, 109], [595, 109]];
    const streets = [
        [[-10, 57], [173, 57], [246, 16], [405, 16], [491, 60], [711, 60]],
        [[-10, 119], [150, 119], [232, 75], [422, 75], [496, 109], [711, 109]],
        [[-10, 184], [83, 184], [170, 147], [263, 147], [331, 117], [434, 117], [485, 139], [711, 139]],
        [[-10, 243], ...route, [711, 109]],
        [[-10, 300], [186, 300], [262, 251], [377, 251], [456, 214], [711, 214]],
        [[189, 330], [274, 292], [428, 292], [506, 253], [711, 253]],
        [[30, -10], [42, 83], [71, 119], [71, 243], [112, 330]],
        [[136, -10], [152, 62], [150, 119], [119, 170], [125, 239], [152, 330]],
        [[235, -10], [246, 16], [254, 106], [263, 147], [224, 201], [257, 248], [267, 330]],
        [[327, -10], [332, 75], [315, 140], [324, 201], [361, 246], [367, 330]],
        [[413, -10], [410, 56], [422, 75], [434, 117], [450, 155], [456, 214], [428, 292], [428, 330]],
        [[559, -10], [554, 59], [570, 109], [546, 150], [548, 215], [573, 253], [568, 330]],
        [[635, -10], [619, 65], [630, 112], [605, 169], [604, 218], [639, 256], [641, 330]],
        [[694, -10], [674, 62], [682, 114], [657, 180], [671, 236], [690, 275], [686, 330]],
        [[355, 329], [429, 319], [507, 289], [607, 285], [703, 301]],
    ];
    const parks = [
        [[-10, 5], [28, 5], [34, 53], [-10, 53]],
        [[76, 185], [116, 171], [121, 238], [77, 238]],
        [[385, 160], [441, 160], [449, 211], [407, 231], [366, 211]],
        [[554, 151], [605, 152], [586, 208], [554, 208]],
        [[575, 290], [605, 287], [634, 292], [635, 330], [571, 330]],
    ];

    function line(points) {
        context.beginPath();
        context.moveTo(...points[0]);
        points.slice(1).forEach(point => context.lineTo(...point));
    }

    function streetLayer(color, weight) {
        context.lineWidth = weight;
        context.strokeStyle = color;
        streets.forEach(street => {
            line(street);
            context.stroke();
        });
    }

    function pointBetween(start, end, fraction) {
        return start.map((coordinate, axis) => coordinate + (end[axis] - coordinate) * fraction);
    }

    function roundedRoute(points) {
        const rounded = [points[0]];
        for (let index = 1; index < points.length - 1; index++) {
            const corner = points[index];
            const entry = pointBetween(corner, points[index - 1], 0.19);
            const exit = pointBetween(corner, points[index + 1], 0.19);
            rounded.push(entry);
            for (let step = 1; step <= 6; step++) {
                const progress = step / 6;
                const first = pointBetween(entry, corner, progress);
                const second = pointBetween(corner, exit, progress);
                rounded.push(pointBetween(first, second, progress));
            }
        }
        rounded.push(points.at(-1));
        return rounded;
    }

    const path = roundedRoute(route);

    function drawMap() {
        const bounds = map.getBoundingClientRect();
        const ratio = Math.min(window.devicePixelRatio || 1, 2);
        const styles = getComputedStyle(map);
        const color = name => styles.getPropertyValue(`--map-${name}`).trim();
        const building = color('building');
        const darkBuilding = color('building-dark');
        const routeEdge = color('route-edge');
        map.width = Math.round(bounds.width * ratio);
        map.height = Math.round(bounds.height * ratio);
        context.setTransform(map.width / width, 0, 0, map.height / height, 0, 0);
        context.lineJoin = 'round';
        context.lineCap = 'round';
        context.fillStyle = color('base');
        context.fillRect(0, 0, width, height);

        // Muted building footprints and parks keep the navigation line readable.
        for (let row = 0; row < 13; row++) {
            for (let column = 0; column < 31; column++) {
                const variation = (row * 13 + column * 7) % 11;
                if (variation < 2) continue;
                const x = column * 24 + row % 3 * 4;
                const y = row * 27 + variation % 3 * 3;
                context.fillStyle = variation < 6 ? building : darkBuilding;
                context.fillRect(x, y, 9 + variation, 9 + variation % 5);
            }
        }
        context.fillStyle = color('park');
        parks.forEach(park => {
            line(park);
            context.closePath();
            context.fill();
        });
        streetLayer(color('road-edge'), 9);
        streetLayer(color('road'), 7);

        line(path);
        context.strokeStyle = routeEdge;
        context.lineWidth = 9;
        context.stroke();
        context.strokeStyle = color('route');
        context.lineWidth = 4.5;
        context.stroke();

        const [pickupX, pickupY] = route[0];
        const [dropoffX, dropoffY] = route.at(-1);
        context.fillStyle = color('marker');
        context.strokeStyle = routeEdge;
        context.lineWidth = 3;
        context.beginPath();
        context.ellipse(pickupX, pickupY, 6.5, 6.5, 0, 0, 2 * Math.PI);
        context.fill();
        context.stroke();
        context.fillRect(dropoffX - 6, dropoffY - 6, 12, 12);
        context.strokeRect(dropoffX - 6, dropoffY - 6, 12, 12);
    }

    const distances = [0];
    for (let index = 1; index < path.length; index++) {
        const [previousX, previousY] = path[index - 1];
        const [x, y] = path[index];
        distances.push(distances.at(-1) + Math.hypot(x - previousX, y - previousY));
    }
    const totalDistance = distances.at(-1);
    const stops = path.map(([x, y], index) => {
        const previous = path[Math.max(0, index - 1)];
        const tilt = Math.atan2(y - previous[1], x - previous[0]) * 8;
        return {
            left: `${x / width * 100}%`,
            top: `${y / height * 100}%`,
            transform: `translate(-50%, -87%) rotate(${tilt}deg)`,
            opacity: 1,
            offset: 0.08 + distances[index] / totalDistance * 0.8,
        };
    });

    const motionPreference = matchMedia('(prefers-reduced-motion: reduce)');
    let animation;
    function updateMotionButton() {
        const paused = animation.playState === 'paused';
        const label = paused ? 'Play route animation' : 'Pause route animation';
        motionButton.setAttribute('aria-label', label);
        motionButton.title = label;
        motionButton.firstElementChild.textContent = paused ? '▶' : 'Ⅱ';
    }

    function updateMotion() {
        animation?.cancel();
        motionButton.hidden = motionPreference.matches;
        if (motionPreference.matches) return;
        const first = stops[0];
        const last = stops.at(-1);
        animation = rider.animate([
            { ...first, offset: 0, opacity: 0 },
            { ...first, offset: 0.035 },
            ...stops,
            { ...last, offset: 0.935 },
            { ...last, offset: 0.975, opacity: 0 },
            { ...last, offset: 1, opacity: 0 },
        ], { duration: 12000, iterations: Infinity });
        updateMotionButton();
    }

    motionButton.addEventListener('click', () => {
        if (animation.playState === 'paused') animation.play();
        else animation.pause();
        updateMotionButton();
    });
    drawMap();
    new ResizeObserver(drawMap).observe(map);
    document.addEventListener('quickdrop:theme-change', drawMap);
    motionPreference.addEventListener('change', updateMotion);
    updateMotion();
})();
