function txwtf.core.num_children(obj_id)
   -- Return the number of children of the object
   local obj_keys = redis.call('hkeys', obj_id)
   local vals = {}
   local num_children = 0
   if txwtf.core.tablelength(obj_keys) > 0 then
      vals = redis.call('hmget', obj_id, unpack(obj_keys))
   else
      return num_children
   end
   local obj = txwtf.core.zip(obj_keys, vals)

   -- first, check for a list
   local list_key = obj_id.."::list"
   if redis.call('exists', list_key) == 1 then
     num_children = redis.call("llen", list_key)
   end

   -- then check object keys
   local prefix = txwtf.child_prefix
   for i=1,txwtf.core.tablelength(obj_keys) do
      local obj_key = obj_keys[i]
      if txwtf.core.startswith(obj_key, prefix) then
	 num_children = num_children + 1
      end
   end

   return num_children
end
