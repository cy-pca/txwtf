/**
 * TX.WTF Post Embed Script
 * 
 * This script enhances embedded TX.WTF posts with interactive features.
 * Include this script at the end of any page that contains TX.WTF embeds.
 */

(function() {
    'use strict';
    
    // Find all TX.WTF embeds on the page
    const embeds = document.querySelectorAll('.txwtf-embed');
    
    embeds.forEach(embed => {
        // Add hover effect
        embed.style.transition = 'box-shadow 0.2s ease, transform 0.2s ease';
        
        embed.addEventListener('mouseenter', function() {
            this.style.boxShadow = '0 4px 20px rgba(0, 0, 0, 0.2)';
            this.style.transform = 'translateY(-2px)';
        });
        
        embed.addEventListener('mouseleave', function() {
            this.style.boxShadow = 'none';
            this.style.transform = 'none';
        });
        
        // Make videos responsive
        const videos = embed.querySelectorAll('video');
        videos.forEach(video => {
            video.style.maxWidth = '100%';
            video.style.height = 'auto';
        });
        
        // Make iframes (video embeds) responsive
        const iframes = embed.querySelectorAll('iframe');
        iframes.forEach(iframe => {
            // Already handled by wrapper div in embed code
        });
        
        // Add TX.WTF branding if not present
        if (!embed.querySelector('.txwtf-brand')) {
            const brand = document.createElement('div');
            brand.className = 'txwtf-brand';
            brand.style.cssText = 'text-align:right;font-size:11px;color:#888;margin-top:8px;';
            brand.innerHTML = 'Powered by <a href="https://tx.wtf" target="_blank" rel="noopener" style="color:inherit;text-decoration:none;font-weight:600;">TX.WTF</a>';
            embed.appendChild(brand);
        }
    });
    
    console.log(`TX.WTF: Enhanced ${embeds.length} embed(s)`);
})();
