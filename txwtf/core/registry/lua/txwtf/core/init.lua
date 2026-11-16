-- Core routines for storing and manipulating an object hierarchy on redis.

txwtf.core = {}


-- TODO: add txwtf.core.inflate to convert a collapsed dict list into
-- a mapping to simulate passing kwargs from python. This would
-- be really useful for txwtf.core.obj_find and others
