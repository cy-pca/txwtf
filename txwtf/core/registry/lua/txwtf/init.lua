-- initialization of txwtf redis lua package. Everything else will
-- include this.

local txwtf = {}

-- unix epoch
txwtf.default_create_time = "0.0"

-- txwtf state object root hash object key
txwtf.root_id = "txwtf_1"

-- the prefix of hash object attribs that are keys of subordinate objects
txwtf.child_prefix = "_txwtf_child__"

-- nil string representing nil in lists without causing problems
-- returning real nil in a list through the redis API.
txwtf.NIL = "__nil__"
