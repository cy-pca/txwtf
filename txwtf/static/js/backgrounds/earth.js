/**
 * Earth WebGL Background
 * 
 * Renders a rotating 3D Earth with atmosphere and starfield background.
 * Adapted from sscore satellite visualization (without satellite data).
 * 
 * Sources:
 * - https://codepen.io/qkevinto/pen/EVGrGq
 * - https://en.threejs-university.com/2021/08/04/satellite-placing-a-3d-object-into-orbit-around-a-target/
 */

import * as THREE from 'three';
import { OrbitControls } from 'three/addons/controls/OrbitControls.js';

/**
 * EarthBackground class - manages the 3D Earth scene
 */
export class EarthBackground {
    constructor(container) {
        this.container = container;
        this.renderer = null;
        this.scene = null;
        this.camera = null;
        this.earth = null;
        this.galaxy = null;
        this.orbitControls = null;
        this.clock = null;
        this.animationId = null;
        this.isRunning = false;
        
        // Configuration
        this.cameraRotation = this._calculateInitialRotation();
        // Earth rotation: visible rotation speed (about 1 rotation per 2 minutes for subtle effect)
        this.earthRotationSpeed = (2 * Math.PI) / 120; // radians per second
        // Camera orbital rotation (slower, subtle)
        this.cameraRotationSpeed = 0.0002;
        this.cameraAutoRotation = true;
        
        // Camera position - closer and offset to the left for satellite-like view
        this.cameraDistance = 1.8;
        // Horizontal offset to position earth on the right side of screen
        this.earthOffsetX = 0.7;
        // Vertical offset for slight tilt
        this.earthOffsetY = -0.2;
        
        // Texture URLs (local static assets)
        this.textureUrls = {
            earthMap: '/static/textures/earthmap1k.jpg',
            earthBump: '/static/textures/earthbump1k.jpg',
            earthSpec: '/static/textures/earthspec1k.jpg',
            earthCloud: '/static/textures/earthcloudmap.jpg',
            earthCloudTrans: '/static/textures/earthcloudmaptrans.jpg',
            starfield: '/static/textures/starfield.png'
        };
    }
    
    /**
     * Calculate initial earth rotation based on current time of day.
     * The Earth rotates ~15 degrees per hour. We align so that
     * noon UTC corresponds to the Atlantic Ocean facing the camera.
     */
    _calculateInitialRotation() {
        const now = new Date();
        const utcHours = now.getUTCHours();
        const utcMinutes = now.getUTCMinutes();
        const utcSeconds = now.getUTCSeconds();
        
        // Total hours since midnight UTC
        const totalHours = utcHours + utcMinutes / 60 + utcSeconds / 3600;
        
        // Earth rotates 360 degrees in 24 hours = 15 degrees per hour
        // At noon UTC (12:00), we want longitude 0 (Greenwich) facing camera
        // Rotation in radians: (hours - 12) * 15 degrees * (PI/180)
        const degreesPerHour = 15;
        const rotationDegrees = (totalHours - 12) * degreesPerHour;
        const rotationRadians = rotationDegrees * (Math.PI / 180);
        
        return rotationRadians;
    }

    /**
     * Initialize the Earth background scene
     */
    init() {
        if (this.isRunning) {
            console.warn('EarthBackground already running');
            return;
        }

        // Scene setup
        this.scene = new THREE.Scene();
        
        // Renderer setup
        this.renderer = new THREE.WebGLRenderer({ 
            antialias: true,
            alpha: true 
        });
        this.renderer.setPixelRatio(Math.min(window.devicePixelRatio, 2)); // Limit for performance
        this.renderer.setSize(this.container.clientWidth, this.container.clientHeight);
        this.container.appendChild(this.renderer.domElement);

        // Camera setup - position for satellite view
        const aspect = this.container.clientWidth / this.container.clientHeight;
        this.camera = new THREE.PerspectiveCamera(45, aspect, 0.1, 1500);
        this.camera.position.set(this.cameraDistance, this.earthOffsetY, 0);
        this.scene.add(this.camera);

        // Orbit controls (for user interaction)
        this.orbitControls = new OrbitControls(this.camera, this.renderer.domElement);
        this.orbitControls.enableDamping = true;
        this.orbitControls.dampingFactor = 0.05;
        this.orbitControls.enablePan = false;
        this.orbitControls.minDistance = 1.2;
        this.orbitControls.maxDistance = 10;
        this.orbitControls.enabled = !this.cameraAutoRotation;

        // Lighting - sun-like directional light
        const spotLight = new THREE.SpotLight(0xffffff, 1, 0, 10, 2);
        spotLight.position.set(4, 0, 2);
        this.scene.add(spotLight);

        // Ambient light for softer shadows
        const ambientLight = new THREE.AmbientLight(0x333333);
        this.scene.add(ambientLight);

        // Create Earth - offset to the right of screen
        this.earth = this.createPlanet({
            surface: {
                size: 1.0,
                material: {
                    bumpScale: 0.05,
                    specular: new THREE.Color('grey'),
                    shininess: 10
                },
                textures: {
                    map: this.textureUrls.earthMap,
                    bumpMap: this.textureUrls.earthBump,
                    specularMap: this.textureUrls.earthSpec
                }
            },
            atmosphere: {
                size: 0.006,
                material: {
                    opacity: 0.8
                },
                textures: {
                    map: this.textureUrls.earthCloud,
                    alphaMap: this.textureUrls.earthCloudTrans
                },
                glow: {
                    size: 0.04,
                    intensity: 0.7,
                    fade: 7,
                    color: 0x93cfef
                }
            }
        });
        
        // Position earth to the right side of the screen
        this.earth.position.set(this.earthOffsetX, 0, 0);
        // Set initial rotation based on time of day
        this.earth.rotation.y = this.cameraRotation;
        
        this.scene.add(this.earth);

        // Create galaxy/starfield background
        this.createGalaxy();

        // Clock for animation timing
        this.clock = new THREE.Clock();

        // Handle window resize
        this.handleResize = this.handleResize.bind(this);
        window.addEventListener('resize', this.handleResize);

        // Start animation
        this.isRunning = true;
        this.animate();

        console.log('EarthBackground initialized');
    }

    /**
     * Create a planet with surface, atmosphere, and glow
     */
    createPlanet(options) {
        const planet = new THREE.Object3D();

        // Create surface
        const surfaceGeometry = new THREE.SphereGeometry(options.surface.size, 32, 32);
        const surfaceMaterial = new THREE.MeshPhongMaterial(options.surface.material);
        const surface = new THREE.Mesh(surfaceGeometry, surfaceMaterial);
        surface.name = 'surface';
        planet.add(surface);

        // Load surface textures
        const textureLoader = new THREE.TextureLoader();
        textureLoader.crossOrigin = 'anonymous';
        
        for (const [property, url] of Object.entries(options.surface.textures)) {
            textureLoader.load(url, (texture) => {
                surfaceMaterial[property] = texture;
                surfaceMaterial.needsUpdate = true;
            });
        }

        // Create atmosphere
        const atmosphereGeometry = new THREE.SphereGeometry(
            options.surface.size + options.atmosphere.size, 32, 32
        );
        const atmosphereMaterial = new THREE.MeshPhongMaterial({
            side: THREE.DoubleSide,
            transparent: true,
            ...options.atmosphere.material
        });
        const atmosphere = new THREE.Mesh(atmosphereGeometry, atmosphereMaterial);
        atmosphere.name = 'atmosphere';
        planet.add(atmosphere);

        // Load atmosphere textures
        for (const [property, url] of Object.entries(options.atmosphere.textures)) {
            textureLoader.load(url, (texture) => {
                atmosphereMaterial[property] = texture;
                atmosphereMaterial.needsUpdate = true;
            });
        }

        // Create atmospheric glow
        const glowGeometry = new THREE.SphereGeometry(
            options.surface.size + options.atmosphere.size + options.atmosphere.glow.size,
            32, 32
        );
        const glowMaterial = this.createGlowMaterial(
            options.atmosphere.glow.intensity,
            options.atmosphere.glow.fade,
            options.atmosphere.glow.color
        );
        const atmosphericGlow = new THREE.Mesh(glowGeometry, glowMaterial);
        atmosphericGlow.name = 'atmosphericGlow';
        planet.add(atmosphericGlow);

        // Configure shadows
        planet.receiveShadow = true;
        planet.castShadow = true;

        return planet;
    }

    /**
     * Create glow shader material for atmospheric effect
     */
    createGlowMaterial(intensity, fade, color) {
        return new THREE.ShaderMaterial({
            uniforms: {
                'c': { type: 'f', value: intensity },
                'p': { type: 'f', value: fade },
                glowColor: { type: 'c', value: new THREE.Color(color) },
                viewVector: { type: 'v3', value: this.camera ? this.camera.position : new THREE.Vector3() }
            },
            vertexShader: `
                uniform vec3 viewVector;
                uniform float c;
                uniform float p;
                varying float intensity;
                void main() {
                    vec3 vNormal = normalize(normalMatrix * normal);
                    vec3 vNormel = normalize(normalMatrix * viewVector);
                    intensity = pow(c - dot(vNormal, vNormel), p);
                    gl_Position = projectionMatrix * modelViewMatrix * vec4(position, 1.0);
                }
            `,
            fragmentShader: `
                uniform vec3 glowColor;
                varying float intensity;
                void main() {
                    vec3 glow = glowColor * intensity;
                    gl_FragColor = vec4(glow, 1.0);
                }
            `,
            side: THREE.BackSide,
            blending: THREE.AdditiveBlending,
            transparent: true
        });
    }

    /**
     * Create the starfield galaxy background
     */
    createGalaxy() {
        const galaxyGeometry = new THREE.SphereGeometry(100, 32, 32);
        const galaxyMaterial = new THREE.MeshBasicMaterial({
            side: THREE.BackSide
        });
        this.galaxy = new THREE.Mesh(galaxyGeometry, galaxyMaterial);

        const textureLoader = new THREE.TextureLoader();
        textureLoader.crossOrigin = 'anonymous';
        textureLoader.load(this.textureUrls.starfield, (texture) => {
            galaxyMaterial.map = texture;
            galaxyMaterial.needsUpdate = true;
            this.scene.add(this.galaxy);
        });
    }

    /**
     * Handle window resize
     */
    handleResize() {
        if (!this.container || !this.camera || !this.renderer) return;

        const width = this.container.clientWidth;
        const height = this.container.clientHeight;

        this.camera.aspect = width / height;
        this.camera.updateProjectionMatrix();
        this.renderer.setSize(width, height);
    }

    /**
     * Animation loop
     */
    animate() {
        if (!this.isRunning) return;

        this.animationId = requestAnimationFrame(() => this.animate());

        const delta = this.clock.getDelta();

        // Rotate Earth - visible rotation speed
        if (this.earth) {
            this.earth.rotation.y += this.earthRotationSpeed * delta;
            
            const atmosphere = this.earth.getObjectByName('atmosphere');
            if (atmosphere) {
                // Clouds rotate slightly faster than surface for visual interest
                atmosphere.rotation.y += this.earthRotationSpeed * 1.15 * delta;
            }
        }

        // Subtle camera orbital motion around the earth
        if (this.cameraAutoRotation && this.earth) {
            // Very slow camera orbit for subtle movement
            const orbitSpeed = this.cameraRotationSpeed * delta;
            
            // Get current camera position relative to earth
            const earthPos = this.earth.position;
            const relX = this.camera.position.x - earthPos.x;
            const relZ = this.camera.position.z - earthPos.z;
            
            // Rotate around earth
            const cos = Math.cos(orbitSpeed);
            const sin = Math.sin(orbitSpeed);
            const newRelX = relX * cos - relZ * sin;
            const newRelZ = relX * sin + relZ * cos;
            
            this.camera.position.x = earthPos.x + newRelX;
            this.camera.position.z = earthPos.z + newRelZ;
            
            // Always look at the earth
            this.camera.lookAt(earthPos);
        }

        // Update orbit controls
        if (this.orbitControls && this.orbitControls.enabled) {
            this.orbitControls.update();
        }

        // Render
        this.renderer.render(this.scene, this.camera);
    }

    /**
     * Enable/disable user interaction with orbit controls
     */
    setInteractive(enabled) {
        this.cameraAutoRotation = !enabled;
        if (this.orbitControls) {
            this.orbitControls.enabled = enabled;
        }
    }

    /**
     * Set camera auto-rotation speed
     */
    setRotationSpeed(speed) {
        this.cameraRotationSpeed = speed;
    }

    /**
     * Destroy and cleanup the scene
     */
    destroy() {
        this.isRunning = false;

        // Cancel animation
        if (this.animationId) {
            cancelAnimationFrame(this.animationId);
            this.animationId = null;
        }

        // Remove resize listener
        window.removeEventListener('resize', this.handleResize);

        // Dispose of Three.js objects
        if (this.scene) {
            this.scene.traverse((object) => {
                if (object.geometry) {
                    object.geometry.dispose();
                }
                if (object.material) {
                    if (Array.isArray(object.material)) {
                        object.material.forEach(material => this.disposeMaterial(material));
                    } else {
                        this.disposeMaterial(object.material);
                    }
                }
            });
        }

        // Remove renderer from DOM
        if (this.renderer) {
            this.renderer.dispose();
            if (this.renderer.domElement && this.renderer.domElement.parentNode) {
                this.renderer.domElement.parentNode.removeChild(this.renderer.domElement);
            }
        }

        // Clear references
        this.scene = null;
        this.camera = null;
        this.renderer = null;
        this.earth = null;
        this.galaxy = null;
        this.orbitControls = null;
        this.clock = null;

        console.log('EarthBackground destroyed');
    }

    /**
     * Dispose of material and its textures
     */
    disposeMaterial(material) {
        if (material.map) material.map.dispose();
        if (material.bumpMap) material.bumpMap.dispose();
        if (material.specularMap) material.specularMap.dispose();
        if (material.alphaMap) material.alphaMap.dispose();
        material.dispose();
    }
}

// Export factory function for easy instantiation
export function createEarthBackground(container) {
    const background = new EarthBackground(container);
    background.init();
    return background;
}
