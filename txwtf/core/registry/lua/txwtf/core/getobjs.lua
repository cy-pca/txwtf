function txwtf.core.getobjs(obj_ids, depths)
   local retvals = {}
   for i=1,txwtf.core.tablelength(obj_ids) do
      local retval = txwtf.core.getobj(obj_ids[i], depths[i])
      -- avoid truncating tables with nil if an obj_id is invalid
      if retval == nil then
	 retval = {}
      end
      table.insert(retvals, retval)
   end
   return retvals
end
