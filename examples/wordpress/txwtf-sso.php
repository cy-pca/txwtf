<?php
/**
 * Plugin Name: tx.wtf SSO glue
 * Description: Adds PKCE (S256), group-to-role mapping (a primary role plus optional additive group roles), a branded sign-in card, and tx.wtf profile/avatar/bio sync to the OpenID Connect Generic Client plugin, so it can talk to tx.wtf.
 * Version:     1.3.1
 * Author:      atxcf
 *
 * Drop this in wp-content/mu-plugins/ on every site that signs in through
 * tx.wtf. Must-use plugins load automatically and cannot be deactivated from
 * the admin UI, which is what you want for something login depends on.
 *
 * WHY THIS EXISTS
 * ---------------
 * tx.wtf requires PKCE with S256 on every authorization request, for every
 * client, with no per-client opt-out (txwtf/api/oidc.py rejects a request
 * whose code_challenge fails ^[A-Za-z0-9_-]{43}$ or whose
 * code_challenge_method is not exactly "S256"). No released version of the
 * OpenID Connect Generic Client plugin sends PKCE -- see
 * https://github.com/oidc-wp/openid-connect-generic/issues/399, open since
 * 2022. Without this shim every login fails at the authorize step: the user
 * signs in successfully and is bounced straight back with
 * error=invalid_request&error_description=PKCE S256 code_challenge required.
 *
 * The usual workaround elsewhere is to disable PKCE enforcement at the
 * provider. That option does not exist here, and would be the wrong trade
 * anyway -- WordPress is a frequent compromise target, and PKCE is what stops
 * a stolen authorization code being redeemed by anyone but the browser that
 * started the flow.
 *
 * Requires: OpenID Connect Generic Client >= 3.11.3. Earlier versions did not
 * verify ID token signatures against JWKS at all (3.11.0 added it), i.e. they
 * accepted forgeable tokens.
 */

if ( ! defined( 'ABSPATH' ) ) {
	exit;
}

const TXWTF_SSO_PKCE_TTL = 300;

/**
 * base64url with padding stripped, per RFC 7636.
 */
function txwtf_sso_b64url( string $bytes ): string {
	return rtrim( strtr( base64_encode( $bytes ), '+/', '-_' ), '=' );
}

function txwtf_sso_transient_key( string $state ): string {
	return 'txwtf_pkce_' . md5( $state );
}

/**
 * Append the PKCE challenge to the authorization URL, and stash the verifier
 * against the plugin's own state value so the token exchange can find it.
 *
 * Keying on state rather than the session means this survives a user with
 * several tabs open: each flow carries its own state and therefore its own
 * verifier. Keying on the session would let one tab's exchange consume
 * another tab's verifier and fail both.
 */
add_filter(
	'openid-connect-generic-auth-url',
	function ( $url ) {
		// Idempotent on purpose. If anything applies this filter twice the URL
		// ends up carrying two different challenges while the transient holds
		// only the second verifier, and the exchange then fails with an error
		// that looks nothing like its cause. Observed during commissioning.
		if ( false !== strpos( (string) $url, 'code_challenge=' ) ) {
			return $url;
		}

		try {
			$verifier = txwtf_sso_b64url( random_bytes( 32 ) );
		} catch ( Exception $e ) {
			// No CSPRNG: send the user nowhere rather than downgrade to a
			// predictable verifier, which would be worse than no PKCE at all.
			error_log( 'txwtf-sso: random_bytes() failed, refusing to build a PKCE challenge: ' . $e->getMessage() );
			return $url;
		}

		$challenge = txwtf_sso_b64url( hash( 'sha256', $verifier, true ) );

		// A padded or +/ flavoured digest fails the provider's shape check and
		// produces an error indistinguishable from sending no PKCE at all, so
		// assert the shape here where the cause is obvious.
		if ( 43 !== strlen( $challenge ) ) {
			error_log( 'txwtf-sso: computed challenge is ' . strlen( $challenge ) . ' chars, expected 43; not appending PKCE' );
			return $url;
		}

		$query = array();
		parse_str( (string) wp_parse_url( $url, PHP_URL_QUERY ), $query );
		if ( empty( $query['state'] ) ) {
			error_log( 'txwtf-sso: no state in the auth URL; cannot correlate a PKCE verifier' );
			return $url;
		}

		set_transient( txwtf_sso_transient_key( $query['state'] ), $verifier, TXWTF_SSO_PKCE_TTL );

		return $url
			. '&code_challenge=' . rawurlencode( $challenge )
			. '&code_challenge_method=S256';
	},
	10,
	1
);

/**
 * Put the verifier into the token request.
 *
 * Keyed off grant_type rather than the $operation string: the literal has
 * moved between plugin releases, grant_type has not.
 */
add_filter(
	'openid-connect-generic-alter-request',
	function ( $request, $operation = '' ) {
		if ( empty( $request['body']['grant_type'] ) || 'authorization_code' !== $request['body']['grant_type'] ) {
			return $request;
		}

		$state = isset( $_GET['state'] ) ? sanitize_text_field( wp_unslash( $_GET['state'] ) ) : '';
		if ( '' === $state ) {
			return $request;
		}

		$key      = txwtf_sso_transient_key( $state );
		$verifier = get_transient( $key );
		if ( false === $verifier ) {
			error_log( 'txwtf-sso: no PKCE verifier for this state; the token exchange will be refused' );
			return $request;
		}

		$request['body']['code_verifier'] = $verifier;
		// Single use: a verifier that outlives its exchange is a replay
		// primitive, and the code it pairs with is single-use anyway.
		delete_transient( $key );

		return $request;
	},
	10,
	2
);

/**
 * Map the tx.wtf "groups" claim onto a WordPress role.
 *
 * First match wins, in map order, so the map expresses precedence: `root`
 * (the tx.wtf admin group) maps to WordPress administrator, and `user` (the
 * default group every registered account joins) maps to subscriber. The wp-*
 * entries are optional per-site overrides — create them on tx.wtf only if you
 * need finer-grained control than the built-in groups provide.
 *
 * NOTE on `user` -> subscriber: because `user` is the default group every
 * self-registered tx.wtf account holds, this admits anyone who can register at
 * tx.wtf onto the site as a subscriber. That is an intentional choice for these
 * deployments (open subscriber registration against tx.wtf identities). If a
 * site instead wants deny-by-default, drop the `user` row via the
 * `txwtf_sso_role_map` filter so an unmapped account gets no role. Subscriber
 * is a foothold, not a read-only tier -- keep the site's plugins patched.
 *
 * This map yields exactly ONE role and applies it with set_role(), which
 * replaces every role the user holds; that is what makes a demotion stick.
 * Extra roles that should sit alongside it (a `staff` or `beta` role gating a
 * page or feature) belong in the separate `txwtf_sso_group_roles` filter
 * below, whose roles survive this replacement (while one is held, the other
 * roles are removed one by one instead of by set_role()).
 */
function txwtf_sso_role_map(): array {
	return apply_filters(
		'txwtf_sso_role_map',
		array(
			// tx.wtf's built-in admin group -> WordPress administrator.
			'root'          => 'administrator',
			// Optional per-site override groups, created on tx.wtf only if you
			// need finer control than the built-in groups give.
			'wp-admin'      => 'administrator',
			'wp-editor'     => 'editor',
			'wp-author'     => 'author',
			'wp-subscriber' => 'subscriber',
			// tx.wtf's built-in default group -> WordPress subscriber. Every
			// registered tx.wtf account is in `user`, so this is open
			// subscriber registration. Listed last so any wp-* or root grant
			// wins over the baseline subscriber role.
			'user'          => 'subscriber',
		)
	);
}

/**
 * Base name of the usermeta key listing the additive group roles that the
 * login sync itself granted (and so may take away again). Roles held but
 * absent from the list were given by hand, and the sync never removes them.
 *
 * The key actually stored is per site, see txwtf_sso_group_roles_meta_key().
 */
const TXWTF_SSO_GROUP_ROLES_META = 'txwtf_sso_group_roles';

/**
 * Capabilities that rule a role out as an additive group role, whatever the
 * primary map says. Each one is enough on its own to take the site over:
 * change any user's role, change site options (the default role, open
 * registration), or run code through a plugin or theme.
 */
const TXWTF_SSO_GROUP_ROLE_DENY_CAPS = array(
	'manage_options',
	'promote_users',
	'edit_users',
	'activate_plugins',
	'install_plugins',
	'install_themes',
	'edit_plugins',
	'edit_themes',
	'unfiltered_html',
);

/**
 * The per-site usermeta key holding the sync-granted record for $user, e.g.
 * wp_txwtf_sso_group_roles on a single site.
 *
 * Per site because roles are: WordPress stores them under the per-site
 * <prefix>capabilities key, while plain usermeta is shared by every site of a
 * network (and by installs sharing CUSTOM_USER_META_TABLE), and a must-use
 * plugin runs on all of them. A shared record would let one site's grants
 * turn another site's hand grant into a removable one, and let the first
 * site to revoke a role clear the record that the other sites need.
 */
function txwtf_sso_group_roles_meta_key( WP_User $user ): string {
	global $wpdb;
	return $wpdb->get_blog_prefix( $user->get_site_id() ) . TXWTF_SSO_GROUP_ROLES_META;
}

/**
 * Additive group roles: tx.wtf groups that grant an EXTRA WordPress role on
 * top of the single primary role from txwtf_sso_role_map(), e.g. a `staff` or
 * `beta` role that gates a page or feature without touching who is an editor
 * or a subscriber. Empty by default; a site opts in with the filter, mapping
 * group name => role slug (several groups may name the same role, and any one
 * of them grants it):
 *
 *     add_filter( 'txwtf_sso_group_roles', function () {
 *         return array( 'staff' => 'staff', 'beta-testers' => 'beta' );
 *     } );
 *
 * Rules, applied on every login, after the primary role sync:
 *
 *  - A mapped group is in the claim: the role is added (add_role) if the user
 *    lacks it, and recorded as sync-granted in the per-site usermeta key
 *    txwtf_sso_group_roles_meta_key(). A role the user already held by hand
 *    when the group appeared stays a hand grant: the sync never takes over a
 *    grant it did not make.
 *  - No mapped group is left in the claim: the role is removed, but ONLY if
 *    the sync granted it (it is in the record). A role an admin gave by hand
 *    (`wp user add-role <login> <role>`) is never removed by the sync. Note
 *    that saving a user's profile in WP admin, or a bulk "Change role to",
 *    keeps only ONE role (core calls set_role()), so it strips hand grants:
 *    re-add them with wp-cli afterwards.
 *  - set_role() in the primary sync replaces EVERY role, so it is not used
 *    while the user holds an additive role: when the primary role changes,
 *    every other role is removed and then the new one is added, so a
 *    promotion or demotion leaves the additive roles alone, and a login that
 *    dies halfway never loses them. The two rules above then apply. Holding
 *    no additive role, set_role() runs exactly as before.
 *  - An account whose groups map to no primary role loses its other roles but
 *    never its additive ones: they are left in place rather than wiped and
 *    put back, so an account whose only roles are additive costs no write on
 *    a steady-state login. The two rules above still apply: hand-granted
 *    additive roles are kept, sync-granted ones follow the claim (kept, or
 *    added, while a mapped group is present and removed once it is gone). An
 *    additive role can therefore be the only role an account holds; a
 *    deny-by-default site that wants unmapped accounts kept out entirely
 *    enforces that in openid-connect-generic-user-login-test, exactly as it
 *    must for the primary map.
 *  - Refused, with a log line: `administrator` and any role holding one of
 *    TXWTF_SSO_GROUP_ROLE_DENY_CAPS, whatever the primary map says; any role
 *    that is also a value of txwtf_sso_role_map (primary roles are
 *    replace-never-add, and letting this map add one would let privilege
 *    ratchet up); and any role that does not exist on the site (get_role() is
 *    null). A refused role is never granted, but one the sync granted BEFORE
 *    it was refused still follows the claim: once none of its groups is left
 *    in the claim it is removed (and logged as refused for new grants), unless
 *    it is the user's primary role, which the primary sync owns. Otherwise
 *    the record of a refused role is left alone, so a briefly missing role
 *    does not lose track of its grants.
 *  - A role the map no longer names at all keeps its record for as long as the
 *    user still holds the role, so a map entry missing for a login or two does
 *    not turn sync grants into permanent hand grants. Once the user no longer
 *    holds it, the record is dropped, since a stale record could later make
 *    a hand grant of the same role look removable. Every dropped record is
 *    logged.
 *
 * Matching is strict, as in the primary map: only string members of the
 * claim's `groups` can match a group name, so true, 1.0 or false never match
 * a group named '1' or ''. A map entry with an empty group name is skipped,
 * and a list-shaped filter value (array( 'staff' ), a slip for
 * array( 'staff' => 'staff' )) is ignored as a whole; both are logged.
 *
 * Provider-agnostic: only the `groups` claim handed to the login hook is read,
 * so the same rule holds for any issuer the site trusts.
 *
 * With the filter empty (the default) none of this runs: no meta is read or
 * written and the primary sync behaves exactly as it did before.
 *
 * @return array Group name => role slug, as the filter returned it ([] when
 *               the filter is unset, empty, not an array, or a list).
 */
function txwtf_sso_group_role_map(): array {
	$map = apply_filters( 'txwtf_sso_group_roles', array() );
	if ( empty( $map ) ) {
		return array();
	}
	if ( ! is_array( $map ) ) {
		error_log( 'txwtf-sso: txwtf_sso_group_roles filter returned ' . gettype( $map ) . ', expected an array; ignoring it' );
		return array();
	}
	// array_is_list() needs PHP 8.1 (or WordPress 6.5's polyfill).
	if ( array_keys( $map ) === range( 0, count( $map ) - 1 ) ) {
		error_log( sprintf(
			'txwtf-sso: txwtf_sso_group_roles filter returned a list of %d entries, expected group => role pairs such as array( \'staff\' => \'staff\' ); ignoring it',
			count( $map )
		) );
		return array();
	}
	return $map;
}

/**
 * The usable part of the group-role map, keyed by role: drops (and logs) any
 * entry with an empty group name, whose role is not a role name, is too
 * powerful to grant additively, is managed by the primary map, or does not
 * exist on this site.
 *
 * @param array $group_map   txwtf_sso_group_role_map().
 * @param array $primary_map The effective txwtf_sso_role_map().
 * @return array<string,string[]> Role slug => the groups that grant it.
 */
function txwtf_sso_eligible_group_roles( array $group_map, array $primary_map ): array {
	$primary_roles = array_values( $primary_map );
	$by_role       = array();
	foreach ( $group_map as $group => $role ) {
		// (string): PHP turns numeric-string array keys into ints.
		$group = (string) $group;
		if ( '' === $group ) {
			error_log( 'txwtf-sso: group role entry with an empty group name; skipping it' );
			continue;
		}
		if ( ! is_string( $role ) || '' === $role ) {
			error_log( sprintf( 'txwtf-sso: group role for group %s is not a role name; skipping it', $group ) );
			continue;
		}
		if ( 'administrator' === $role ) {
			error_log( sprintf( 'txwtf-sso: group role administrator (group %s) is never granted additively; skipping it', $group ) );
			continue;
		}
		if ( in_array( $role, $primary_roles, true ) ) {
			error_log( sprintf(
				'txwtf-sso: group role %s (group %s) is assigned by txwtf_sso_role_map, which replaces rather than adds; skipping it',
				$role,
				$group
			) );
			continue;
		}
		$role_obj = get_role( $role );
		if ( null === $role_obj ) {
			error_log( sprintf( 'txwtf-sso: group role %s (group %s) does not exist on this site; skipping it', $role, $group ) );
			continue;
		}
		$deny = array_values( array_filter( TXWTF_SSO_GROUP_ROLE_DENY_CAPS, array( $role_obj, 'has_cap' ) ) );
		if ( $deny ) {
			error_log( sprintf(
				'txwtf-sso: group role %s (group %s) has %s, which is never granted additively; skipping it',
				$role,
				$group,
				implode( ',', $deny )
			) );
			continue;
		}
		$by_role[ $role ][] = $group;
	}
	return $by_role;
}

/**
 * Bring the user's additive group roles into line with the claim. Runs after
 * the primary sync; see txwtf_sso_group_role_map() for the rules.
 *
 * @param WP_User  $user      The user being logged in.
 * @param array    $groups    The claim's groups, already normalised to a list.
 * @param array    $group_map txwtf_sso_group_role_map() (non-empty).
 * @param array    $by_role   txwtf_sso_eligible_group_roles(), empty when
 *                            every mapped role is refused.
 * @param string[] $held      Eligible group roles the user held BEFORE the
 *                            primary sync.
 * @param string   $primary   The primary role the claim resolved to, or ''.
 */
function txwtf_sso_sync_group_roles( WP_User $user, array $groups, array $group_map, array $by_role, array $held, string $primary ): void {
	// Strict, like the primary map's in_array( ..., true ): only a string can
	// name a group.
	$names = array_values( array_filter( $groups, 'is_string' ) );

	$key      = txwtf_sso_group_roles_meta_key( $user );
	$stored   = get_user_meta( $user->ID, $key, true );
	$recorded = is_array( $stored ) ? array_values( array_unique( array_filter( $stored, 'is_string' ) ) ) : array();

	// Records of roles refused for new grants this time, or no longer named by
	// the map. A refused role the sync granted earlier still follows the
	// claim: it is removed once none of its groups is left, or a role that
	// became dangerous would be kept for good exactly when it should go. A
	// role missing from the site is never held, so its record is carried over
	// untouched. A role the map no longer names is carried over while the user
	// still holds it, and dropped once they do not.
	$named   = array_values( array_filter( $group_map, 'is_string' ) );
	$granted = array();
	$dropped = array(); // role => why its record was dropped (not removed).
	foreach ( $recorded as $r ) {
		if ( isset( $by_role[ $r ] ) ) {
			continue;
		}
		$has         = in_array( $r, (array) $user->roles, true );
		$role_groups = array();
		foreach ( $group_map as $group => $role ) {
			if ( $r === $role && '' !== (string) $group ) {
				$role_groups[] = (string) $group;
			}
		}
		// Not the primary role, though: that one is the primary sync's.
		if ( $role_groups && $has && $r !== $primary && ! array_intersect( $role_groups, $names ) ) {
			$user->remove_role( $r );
			error_log( sprintf(
				'txwtf-sso: user %s: removed group role %s (no %s group in the claim; role refused for new grants)',
				$user->user_login,
				$r,
				implode( '/', $role_groups )
			) );
			continue;
		}
		if ( in_array( $r, $named, true ) || $has ) {
			$granted[] = $r;
		} else {
			$dropped[ $r ] = 'no longer in txwtf_sso_group_roles and no longer held';
		}
	}

	foreach ( $by_role as $role => $role_groups ) {
		$role     = (string) $role;
		$present  = array_values( array_intersect( $role_groups, $names ) );
		$was_sync = in_array( $role, $recorded, true );
		$had      = in_array( $role, $held, true );
		$has      = in_array( $role, (array) $user->roles, true );

		if ( $present ) {
			if ( ! $has ) {
				$user->add_role( $role );
				error_log( sprintf(
					'txwtf-sso: user %s: %s group role %s (group %s)',
					$user->user_login,
					$had ? 'restored' : 'granted',
					$role,
					implode( ',', $present )
				) );
			}
			// Held by hand before the group showed up: stays a hand grant.
			if ( $was_sync || ! $had ) {
				$granted[] = $role;
			}
		} elseif ( $was_sync ) {
			if ( $has ) {
				$user->remove_role( $role );
			}
			// Logged even when it went during the primary sync (a hook on the
			// role change, say): this is the line that says why it is not
			// coming back.
			if ( $has || $had ) {
				error_log( sprintf(
					'txwtf-sso: user %s: removed group role %s (no %s group in the claim)',
					$user->user_login,
					$role,
					implode( '/', $role_groups )
				) );
			} else {
				// Taken away by hand while the group was still in the claim.
				$dropped[ $role ] = sprintf( 'no longer held, and no %s group in the claim', implode( '/', $role_groups ) );
			}
		} elseif ( $had && ! $has ) {
			// Hand-granted and lost during the primary sync, which leaves the
			// additive roles alone (a hook on the role change, say): put it back.
			$user->add_role( $role );
			error_log( sprintf(
				'txwtf-sso: user %s: restored hand-granted role %s after the primary role sync',
				$user->user_login,
				$role
			) );
		}
	}

	foreach ( $dropped as $r => $why ) {
		error_log( sprintf( 'txwtf-sso: user %s: dropped the sync-granted record of role %s (%s)', $user->user_login, $r, $why ) );
	}

	// Write only on change, so a steady-state login writes nothing.
	sort( $granted );
	$before = $recorded;
	sort( $before );
	if ( $granted === $before ) {
		return;
	}
	if ( $granted ) {
		update_user_meta( $user->ID, $key, $granted );
	} else {
		delete_user_meta( $user->ID, $key );
	}
}

add_action(
	'openid-connect-generic-update-user-using-current-claim',
	function ( $user, $claim ) {
		if ( ! ( $user instanceof WP_User ) ) {
			return;
		}

		$groups = array();
		if ( isset( $claim['groups'] ) ) {
			$groups = is_array( $claim['groups'] ) ? $claim['groups'] : array( $claim['groups'] );
		}

		$map  = txwtf_sso_role_map();
		$role = '';
		// First match wins, in map order, so the map itself expresses
		// precedence rather than relying on however the IdP ordered them.
		foreach ( $map as $group => $candidate ) {
			if ( in_array( $group, $groups, true ) ) {
				$role = $candidate;
				break;
			}
		}

		// set_role() replaces EVERY role the user holds, so snapshot the
		// additive ones first: while any is held the primary sync below
		// removes only the other roles, and txwtf_sso_sync_group_roles()
		// decides which additive ones stay. Empty (and nothing below touches
		// usermeta) unless the site set the txwtf_sso_group_roles filter.
		$group_map   = txwtf_sso_group_role_map();
		$group_roles = $group_map ? txwtf_sso_eligible_group_roles( $group_map, $map ) : array();
		$held        = array_values( array_intersect( (array) $user->roles, array_map( 'strval', array_keys( $group_roles ) ) ) );

		if ( '' === $role ) {
			error_log( sprintf(
				'txwtf-sso: user %s has no mapped group (groups: %s); leaving them with no %s',
				$user->user_login,
				implode( ',', $groups ),
				$group_roles ? 'primary role' : 'role'
			) );
			if ( ! $held ) {
				$user->set_role( '' );
			} else {
				// Strip only the roles that are not additive, rather than
				// set_role( '' ) and putting the additive ones back: that would
				// rewrite the user's capabilities and fire the role actions on
				// every login, and leave a window in which a hand grant is gone.
				foreach ( array_diff( (array) $user->roles, $held ) as $other ) {
					$user->remove_role( $other );
				}
			}
		} elseif ( ! in_array( $role, (array) $user->roles, true ) ) {
			if ( ! $held ) {
				$user->set_role( $role );
			} else {
				// Not set_role(), which would wipe the additive roles for the
				// group-role sync to put back: a login that died in between
				// would lose them. Old roles go first, so dying halfway leaves
				// the account with less, never more.
				foreach ( array_diff( (array) $user->roles, $held ) as $other ) {
					$user->remove_role( $other );
				}
				$user->add_role( $role );
			}
		}

		// Even when every mapped role is refused: a role the sync granted
		// before it was refused must still go when its group does.
		if ( $group_map ) {
			txwtf_sso_sync_group_roles( $user, $groups, $group_map, $group_roles, $held, $role );
		}
	},
	10,
	2
);

/**
 * Usermeta key holding the tx.wtf avatar URL for a linked user.
 */
const TXWTF_SSO_AVATAR_META = 'txwtf_sso_avatar';

/**
 * Mirror tx.wtf profile fields onto the WordPress user on every login.
 *
 * The OpenID Connect Generic plugin stores the raw claim set but does nothing
 * with `picture`, and WordPress core has no concept of a remote avatar at all --
 * it renders Gravatar from the account's email hash. So two things are needed
 * that the plugin does not do: stash the tx.wtf avatar URL (the `get_avatar_data`
 * filter below serves it) and populate first/last name from the identity claims.
 *
 * Runs on every login, like the role sync, so a changed avatar or a renamed
 * account propagates rather than being frozen at first login.
 */
add_action(
	'openid-connect-generic-update-user-using-current-claim',
	function ( $user, $claim ) {
		if ( ! ( $user instanceof WP_User ) ) {
			return;
		}

		// Avatar. Accept only an https URL: `picture` is reflected verbatim into
		// an <img src> for every visitor who sees this user, so a non-https or
		// malformed value must fall back to the default rather than be trusted.
		// esc_url_raw() with an https-only allow-list drops javascript:, data:,
		// http: and anything unparseable.
		$picture = isset( $claim['picture'] ) ? trim( (string) $claim['picture'] ) : '';
		$picture = '' === $picture ? '' : esc_url_raw( $picture, array( 'https' ) );
		if ( '' !== $picture ) {
			update_user_meta( $user->ID, TXWTF_SSO_AVATAR_META, $picture );
		} else {
			// tx.wtf supplied no usable picture -> stop overriding Gravatar.
			delete_user_meta( $user->ID, TXWTF_SSO_AVATAR_META );
		}

		// First / last name. Prefer the dedicated claims; fall back to splitting
		// the single `name` so this keeps working against an older provider that
		// emits only `name`. first_name/last_name are plain usermeta, so write
		// them directly and skip wp_update_user's wider side effects.
		$first = isset( $claim['given_name'] ) ? sanitize_text_field( (string) $claim['given_name'] ) : '';
		$last  = isset( $claim['family_name'] ) ? sanitize_text_field( (string) $claim['family_name'] ) : '';
		if ( '' === $first && '' === $last && ! empty( $claim['name'] ) ) {
			$bits  = preg_split( '/\s+/', trim( (string) $claim['name'] ), 2 );
			$first = isset( $bits[0] ) ? sanitize_text_field( $bits[0] ) : '';
			$last  = isset( $bits[1] ) ? sanitize_text_field( $bits[1] ) : '';
		}
		if ( '' !== $first ) {
			update_user_meta( $user->ID, 'first_name', $first );
		}
		if ( '' !== $last ) {
			update_user_meta( $user->ID, 'last_name', $last );
		}

		// Bio ("Biographical Info", usermeta key `description`). tx.wtf's own
		// claim -- no OIDC standard claim covers a free-text bio -- and already
		// truncated to 500 chars provider-side, so no length handling needed
		// here. sanitize_textarea_field() (not sanitize_text_field()) preserves
		// the newlines a bio is likely to contain.
		if ( isset( $claim['txwtf_description'] ) && '' !== trim( (string) $claim['txwtf_description'] ) ) {
			update_user_meta( $user->ID, 'description', sanitize_textarea_field( (string) $claim['txwtf_description'] ) );
		}
	},
	10,
	2
);

/**
 * Resolve the $id_or_email argument WordPress passes to the avatar functions to
 * a local user ID, or 0 when it cannot be tied to one (so we fall through to
 * Gravatar). WordPress hands this filter a user ID, email string, WP_User,
 * WP_Post, or WP_Comment depending on the call site.
 */
function txwtf_sso_avatar_user_id( $id_or_email ): int {
	if ( is_numeric( $id_or_email ) ) {
		return (int) $id_or_email;
	}
	if ( $id_or_email instanceof WP_User ) {
		return (int) $id_or_email->ID;
	}
	if ( $id_or_email instanceof WP_Post ) {
		return (int) $id_or_email->post_author;
	}
	if ( $id_or_email instanceof WP_Comment ) {
		// Only a comment left by a logged-in user has a user_id; anonymous
		// comments (user_id 0) must keep their email-hash Gravatar.
		return (int) $id_or_email->user_id;
	}
	if ( is_string( $id_or_email ) && is_email( $id_or_email ) ) {
		$user = get_user_by( 'email', $id_or_email );
		return $user ? (int) $user->ID : 0;
	}
	return 0;
}

/**
 * Serve the stored tx.wtf avatar in place of Gravatar.
 *
 * `get_avatar_data` is the single choke point behind both get_avatar() (the
 * rendered <img>) and get_avatar_url() (the bare URL), so overriding it here
 * covers the admin bar, author boxes, comment lists, the profile screen, and
 * block/theme templates in one place.
 */
add_filter(
	'get_avatar_data',
	function ( $args, $id_or_email ) {
		$uid = txwtf_sso_avatar_user_id( $id_or_email );
		if ( $uid <= 0 ) {
			return $args;
		}

		$url = get_user_meta( $uid, TXWTF_SSO_AVATAR_META, true );
		if ( ! is_string( $url ) || '' === $url ) {
			return $args;
		}

		$args['url']          = $url;
		$args['found_avatar'] = true;
		return $args;
	},
	10,
	2
);


/* ---------------------------------------------------------------------------
 * Branded sign-in: a tx.wtf login card, offered inline or as a modal.
 *
 * The OpenID Connect Generic plugin ships a bare "Login with OpenID Connect"
 * link with no styling and no indication of whose identity is being used.
 * These sites sign in against tx.wtf and nothing else, so the affordance says
 * so, in tx.wtf's own palette.
 * ------------------------------------------------------------------------- */

/**
 * tx.wtf's palette, lifted from txwtf/static/css/app.css so the card matches
 * the provider's own sign-in page rather than approximating it.
 */
function txwtf_sso_brand(): array {
	return array(
		'primary'      => '#00d1b2',
		'primary_dark' => '#00947e',
		'bg'           => '#1a1a2e',
		'surface'      => '#2d2d44',
		'text'         => '#ffffff',
		'muted'        => '#a8a8b8',
		'border'       => 'rgba(255,255,255,0.1)',
	);
}

/**
 * Where the sign-in button points.
 *
 * Deliberately NOT the provider's authorization URL. Building that URL has a
 * side effect -- the PKCE filter above mints a verifier and stores it in a
 * transient -- so embedding it in the page would burn a transient on every
 * page view by every visitor, logged in or not, whether or not anyone ever
 * clicks it. On a site without an object cache those land in wp_options.
 *
 * This is a static link to our own endpoint; the authorization URL is built
 * once, at the moment someone actually chooses to sign in.
 */
function txwtf_sso_login_link( string $redirect_to = '' ): string {
	$args = array( 'txwtf_sso' => 'login' );
	if ( '' !== $redirect_to ) {
		$args['redirect_to'] = rawurlencode( $redirect_to );
	}
	return add_query_arg( $args, home_url( '/' ) );
}

/**
 * Mint the authorization URL and send the user to it.
 */
add_action(
	'init',
	function () {
		if ( empty( $_GET['txwtf_sso'] ) || 'login' !== $_GET['txwtf_sso'] ) {
			return;
		}

		if ( is_user_logged_in() ) {
			wp_safe_redirect( home_url( '/' ) );
			exit;
		}

		if ( ! class_exists( 'OpenID_Connect_Generic' ) ) {
			error_log( 'txwtf-sso: sign-in requested but the OIDC plugin is not active' );
			wp_safe_redirect( wp_login_url() );
			exit;
		}

		$oidc = OpenID_Connect_Generic::instance();
		if ( ! $oidc || empty( $oidc->client_wrapper ) ) {
			error_log( 'txwtf-sso: OIDC plugin present but client_wrapper is unavailable' );
			wp_safe_redirect( wp_login_url() );
			exit;
		}

		// An attacker-supplied redirect_to must not become an open redirect off
		// this host, so it is validated against the local host allowlist first.
		if ( ! empty( $_GET['redirect_to'] ) ) {
			$target = wp_validate_redirect(
				rawurldecode( wp_unslash( $_GET['redirect_to'] ) ),
				''
			);
			if ( '' !== $target && method_exists( $oidc->client_wrapper, 'save_redirect_cookie' ) ) {
				$oidc->client_wrapper->save_redirect_cookie( $target );
			}
		}

		$url = (string) $oidc->client_wrapper->get_authentication_url();
		if ( '' === $url ) {
			error_log( 'txwtf-sso: the OIDC plugin returned an empty authorization URL' );
			wp_safe_redirect( wp_login_url() );
			exit;
		}

		// Not wp_safe_redirect: this one legitimately leaves for tx.wtf, and
		// the safe variant would strip it back to the local host.
		wp_redirect( $url );
		exit;
	},
	// After the OIDC plugin has built its client_wrapper on init. mu-plugins
	// register first, so the default priority runs too early.
	100
);

/**
 * The card itself. Shared by the shortcode and the modal so there is one
 * piece of markup to keep right.
 */
function txwtf_sso_render_card(): string {
	if ( is_user_logged_in() ) {
		$user = wp_get_current_user();
		return sprintf(
			'<div class="txwtf-card"><p class="txwtf-card-note">Signed in as <strong>%s</strong>.</p>'
			. '<a class="txwtf-btn txwtf-btn-secondary" href="%s">Sign out</a></div>',
			esc_html( $user->display_name ? $user->display_name : $user->user_login ),
			esc_url( wp_logout_url( home_url( '/' ) ) )
		);
	}

	// Current URL, so a visitor lands back where they were rather than on the
	// front page. Built from the request rather than trusting a referrer.
	$here = home_url( add_query_arg( array() ) );

	return sprintf(
		'<div class="txwtf-card">'
		. '<div class="txwtf-card-mark"><span class="txwtf-mark-tx">tx</span><span class="txwtf-mark-dot">.</span><span class="txwtf-mark-wtf">wtf</span></div>'
		. '<p class="txwtf-card-note">Sign in with your tx.wtf identity. This site does not keep a separate password.</p>'
		. '<a class="txwtf-btn" href="%s" rel="nofollow">Sign in with tx.wtf</a>'
		. '<p class="txwtf-card-fine">You will be sent to <span>tx.wtf</span> to authenticate, then returned here.</p>'
		. '</div>',
		esc_url( txwtf_sso_login_link( $here ) )
	);
}

add_shortcode( 'txwtf_login', 'txwtf_sso_render_card' );

/**
 * Styles. Inlined rather than enqueued from a file because a must-use plugin
 * has no reliable URL of its own across these differently-laid-out sites, and
 * the payload is small enough that a second request would cost more than it
 * saves.
 *
 * Everything is namespaced .txwtf- and the overlay is pinned at a very high
 * z-index, because these themes disagree about stacking contexts.
 */
function txwtf_sso_styles(): string {
	$b = txwtf_sso_brand();
	return "
.txwtf-card{background:{$b['bg']};color:{$b['text']};border:1px solid {$b['border']};border-radius:10px;padding:28px 26px;max-width:380px;margin:0 auto;text-align:center;font-family:'Consolas','Monaco',monospace;box-sizing:border-box}
.txwtf-card *{box-sizing:border-box}
.txwtf-card-mark{font-size:30px;font-weight:700;letter-spacing:-1px;margin-bottom:14px;line-height:1}
.txwtf-mark-tx{color:{$b['text']}}
.txwtf-mark-dot{color:{$b['primary']}}
.txwtf-mark-wtf{color:{$b['primary']}}
.txwtf-card-note{color:{$b['muted']};font-size:13px;line-height:1.55;margin:0 0 20px}
.txwtf-card-fine{color:{$b['muted']};font-size:11px;line-height:1.5;margin:14px 0 0;opacity:.75}
.txwtf-card-fine span{color:{$b['primary']}}
.txwtf-btn{display:block;width:100%;padding:12px 18px;background:{$b['primary']};color:#04231f !important;font-family:inherit;font-size:14px;font-weight:700;text-decoration:none !important;border:0;border-radius:6px;cursor:pointer;transition:background .15s ease}
.txwtf-btn:hover,.txwtf-btn:focus{background:{$b['primary_dark']};color:#ffffff !important}
.txwtf-btn-secondary{background:{$b['surface']};color:{$b['text']} !important}
.txwtf-btn-secondary:hover,.txwtf-btn-secondary:focus{background:{$b['surface']};color:{$b['primary']} !important}
.txwtf-modal{position:fixed;top:0;right:0;bottom:0;left:0;z-index:2147483000;display:none;align-items:center;justify-content:center;padding:20px;background:rgba(6,6,16,.78)}
.txwtf-modal[data-open='1']{display:flex}
.txwtf-modal-inner{position:relative;width:100%;max-width:380px}
.txwtf-modal-close{position:absolute;top:-14px;right:-14px;width:32px;height:32px;border-radius:50%;border:1px solid {$b['border']};background:{$b['surface']};color:{$b['text']};font:700 16px/1 'Consolas',monospace;cursor:pointer}
.txwtf-modal-close:hover{background:{$b['primary']};color:#04231f}
@media (max-width:420px){.txwtf-modal-close{top:6px;right:6px}}
";
}

/**
 * The modal, plus the script that opens it.
 *
 * Printed once in the footer on every page so any theme -- classic or block --
 * can trigger it with a plain anchor, which is the only integration point
 * these very different themes share.
 */
add_action(
	'wp_footer',
	function () {
		static $done = false;
		if ( $done ) {
			return;
		}
		$done = true;

		echo '<style id="txwtf-sso-css">' . txwtf_sso_styles() . '</style>';
		?>
<div class="txwtf-modal" id="txwtf-login-modal" role="dialog" aria-modal="true" aria-label="Sign in with tx.wtf" data-open="0">
	<div class="txwtf-modal-inner">
		<button type="button" class="txwtf-modal-close" aria-label="Close">&times;</button>
		<?php echo txwtf_sso_render_card(); // phpcs:ignore WordPress.Security.EscapeOutput ?>
	</div>
</div>
<script id="txwtf-sso-js">
(function () {
	var modal = document.getElementById('txwtf-login-modal');
	if (!modal) { return; }
	var lastFocus = null;

	function openModal(e) {
		if (e) { e.preventDefault(); }
		lastFocus = document.activeElement;
		modal.setAttribute('data-open', '1');
		var btn = modal.querySelector('.txwtf-btn');
		if (btn) { btn.focus(); }
	}

	function closeModal() {
		modal.setAttribute('data-open', '0');
		// Send focus back where it came from, or a keyboard user is dumped at
		// the top of the document with no idea what happened.
		if (lastFocus && lastFocus.focus) { lastFocus.focus(); }
	}

	// Delegated, so links added later (menus, widgets, block markup) work too.
	document.addEventListener('click', function (e) {
		var t = e.target && e.target.closest ? e.target.closest('a,button') : null;
		if (!t) { return; }
		var href = t.getAttribute('href') || '';
		if (href.indexOf('#txwtf-login') === 0 || t.classList.contains('txwtf-login-trigger')) {
			openModal(e);
		}
	});

	modal.querySelector('.txwtf-modal-close').addEventListener('click', closeModal);
	// Backdrop only -- a click inside the card must not dismiss it.
	modal.addEventListener('click', function (e) { if (e.target === modal) { closeModal(); } });
	document.addEventListener('keydown', function (e) {
		if (e.key === 'Escape' && modal.getAttribute('data-open') === '1') { closeModal(); }
	});
}());
</script>
		<?php
	},
	99
);

/**
 * Put "Sign in" (or "Sign out") at the end of the primary menu.
 *
 * Only the primary location: appending to every menu would stamp it into
 * footer and utility menus as well.
 */
add_filter(
	'wp_nav_menu_items',
	function ( $items, $args ) {
		$location = is_object( $args ) && isset( $args->theme_location ) ? $args->theme_location : '';

		// Also match the menu by slug, not just by location. geex3m (0rb.net)
		// registers no menu locations at all, so its menu reaches the page
		// only through the Navigation Menu widget -- which passes no
		// theme_location, and would otherwise never get the sign-in item.
		$slug = '';
		if ( is_object( $args ) && ! empty( $args->menu ) ) {
			$obj  = is_object( $args->menu ) ? $args->menu : wp_get_nav_menu_object( $args->menu );
			$slug = ( $obj && ! empty( $obj->slug ) ) ? $obj->slug : '';
		}

		if ( 'primary' !== $location && 'primary' !== $slug ) {
			return $items;
		}

		if ( is_user_logged_in() ) {
			return $items . sprintf(
				'<li class="menu-item txwtf-menu-item"><a href="%s">Sign out</a></li>',
				esc_url( wp_logout_url( home_url( '/' ) ) )
			);
		}

		// href is the real login link, not "#": with JavaScript off, or before
		// the script runs, clicking still signs the user in rather than
		// silently doing nothing. The class is what upgrades it to a modal.
		return $items . sprintf(
			'<li class="menu-item txwtf-menu-item"><a class="txwtf-login-trigger" href="%s">Sign in</a></li>',
			esc_url( txwtf_sso_login_link( home_url( add_query_arg( array() ) ) ) )
		);
	},
	10,
	2
);

/**
 * The same two links, for themes that have no classic nav menu.
 *
 * Of the four sites this shim runs on, only two use wp_nav_menu(). geex3m
 * (0rb.net) builds its navigation from wp_list_pages() in a sidebar, and
 * twentytwentythree (flatcoiners.com) is a block theme whose header is a
 * core/navigation block. Rather than patch three themes, intercept the output
 * of each mechanism.
 */

/**
 * One <li>, in whichever flavour the caller needs.
 */
function txwtf_sso_nav_items( bool $include_forums = true ): string {
	$out = '';

	// Forums only where bbPress is actually active -- flatcoiners.com has no
	// forum, and a menu link to a 404 is worse than no link.
	if ( $include_forums && function_exists( 'bbp_get_root_slug' ) ) {
		$out .= sprintf(
			'<li class="page_item txwtf-menu-item"><a href="%s">Forums</a></li>',
			esc_url( home_url( '/' . bbp_get_root_slug() . '/' ) )
		);
	}

	if ( is_user_logged_in() ) {
		$out .= sprintf(
			'<li class="page_item txwtf-menu-item"><a href="%s">Sign out</a></li>',
			esc_url( wp_logout_url( home_url( '/' ) ) )
		);
	} else {
		$out .= sprintf(
			'<li class="page_item txwtf-menu-item"><a class="txwtf-login-trigger" href="%s">Sign in</a></li>',
			esc_url( txwtf_sso_login_link( home_url( add_query_arg( array() ) ) ) )
		);
	}

	return $out;
}

/**
 * Classic themes that navigate with wp_list_pages() -- geex3m on 0rb.net.
 *
 * The Latest and Recent Comments pages already appear here on their own, being
 * real pages; only Forums and the sign-in control need adding.
 */
add_filter(
	'wp_list_pages',
	function ( $output ) {
		return $output . txwtf_sso_nav_items( true );
	},
	10,
	1
);

/**
 * Block themes -- twentytwentythree on flatcoiners.com.
 *
 * The navigation block renders a <ul> of items; append ours to the last one so
 * the link inherits the block's own styling instead of fighting it.
 */
add_filter(
	'render_block',
	function ( $content, $block ) {
		if ( empty( $block['blockName'] ) || 'core/navigation' !== $block['blockName'] ) {
			return $content;
		}

		$items = txwtf_sso_nav_items( true );
		if ( '' === $items ) {
			return $content;
		}

		// strrpos, not str_replace: a navigation block can contain nested
		// submenu <ul>s, and appending to the first close tag would bury the
		// link inside a dropdown.
		$pos = strrpos( $content, '</ul>' );
		if ( false === $pos ) {
			return $content;
		}

		return substr( $content, 0, $pos ) . $items . substr( $content, $pos );
	},
	10,
	2
);
