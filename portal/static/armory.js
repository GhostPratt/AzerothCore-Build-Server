/* Character page: render the character's GLB (built by the portal from the
   client's own files) with three.js. The page works without this; the box
   only gains the model. */

(function () {
  'use strict';
  var box = document.getElementById('model');
  if (!box || !box.dataset.src || typeof THREE === 'undefined') return;

  function fail(why) {
    box.className = 'model model-failed';
    box.textContent = '3D model unavailable' + (why ? ' (' + why + ')' : '') + '.';
  }

  var width = box.clientWidth, height = box.clientHeight || Math.round(width * 4 / 3);
  var renderer;
  try {
    renderer = new THREE.WebGLRenderer({ antialias: true, alpha: true });
  } catch (e) { fail('no WebGL'); return; }
  renderer.setPixelRatio(Math.min(window.devicePixelRatio || 1, 2));
  renderer.setSize(width, height);
  renderer.outputEncoding = THREE.sRGBEncoding;
  box.textContent = '';
  box.appendChild(renderer.domElement);

  var scene = new THREE.Scene();
  var camera = new THREE.PerspectiveCamera(35, width / height, 0.05, 100);
  var controls = new THREE.OrbitControls(camera, renderer.domElement);
  controls.enablePan = false;
  controls.enableDamping = true;
  controls.autoRotate = true;
  controls.autoRotateSpeed = 1.2;
  renderer.domElement.addEventListener('pointerdown', function () { controls.autoRotate = false; });
  scene.add(new THREE.AmbientLight(0xffffff, 1.0));

  var clock = new THREE.Clock();
  var mixer = null;
  var note = document.getElementById('model-note');
  if (note) note.textContent = 'loading model…';

  new THREE.GLTFLoader().load(box.dataset.src, function (gltf) {
    var root = gltf.scene;
    scene.add(root);
    // frame the character: fit the bounding box, look at chest height
    var bounds = new THREE.Box3().setFromObject(root);
    var size = new THREE.Vector3(); bounds.getSize(size);
    var center = new THREE.Vector3(); bounds.getCenter(center);
    var h = Math.max(size.y, 0.5);
    controls.target.set(center.x, bounds.min.y + h * 0.5, center.z);
    var dist = h / (2 * Math.tan((camera.fov * Math.PI / 180) / 2)) * 1.25;
    // the model faces -Z; stand the camera in front of it
    camera.position.set(center.x - dist * 0.15, bounds.min.y + h * 0.55, center.z - dist);
    controls.minDistance = dist * 0.4;
    controls.maxDistance = dist * 3;
    controls.update();
    if (gltf.animations && gltf.animations.length) {
      mixer = new THREE.AnimationMixer(root);
      mixer.clipAction(gltf.animations[0]).play();
    }
    if (note) note.textContent = '';
  }, undefined, function (err) {
    fail(err && err.message ? err.message : 'load failed');
  });

  function frame() {
    requestAnimationFrame(frame);
    if (mixer) mixer.update(clock.getDelta());
    controls.update();
    renderer.render(scene, camera);
  }
  frame();

  window.addEventListener('resize', function () {
    var w = box.clientWidth, hh = box.clientHeight || Math.round(w * 4 / 3);
    camera.aspect = w / hh; camera.updateProjectionMatrix(); renderer.setSize(w, hh);
  });
})();
